from dotenv import load_dotenv
load_dotenv()
import calendar
import math
import os
import re
import sys
from datetime import datetime, date
from decimal import Decimal
from io import BytesIO
from functools import wraps

import pymysql
from pymysql.cursors import DictCursor
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, g, jsonify, Response
)
from werkzeug.security import generate_password_hash, check_password_hash
from xml.sax.saxutils import escape as xml_escape

# PDF export needs reportlab (pip install reportlab). The app still runs without it.
try:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    REPORTLAB_AVAILABLE = True
except ImportError:
    REPORTLAB_AVAILABLE = False

app = Flask(__name__)

# Secret key is required for sessions.
# Set SECRET_KEY as an environment variable in production.
app.secret_key = os.environ.get("SECRET_KEY")


@app.template_filter('money')
def money_filter(value):
    """Format a number like 12,345.50 (used in the templates)."""
    return "{:,.2f}".format(float(value or 0))


# ---------------------------------------------------------------
# MySQL configuration
# Values can be overridden with environment variables
# (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME).
# ---------------------------------------------------------------
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", 3306))
DB_USER = os.environ.get("DB_USER", "smartuser")
DB_PASSWORD = os.environ.get("DB_PASSWORD")
DB_NAME = os.environ.get("DB_NAME", "smartmoney_hub")

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

INCOME_CATEGORIES = [
    "Salary", "Freelancing", "Business", "Gift received", "Other income"
]

EXPENSE_CATEGORIES = [
    "Housing", "Food", "Transport", "Education", "Healthcare",
    "Shopping", "Entertainment", "Family Support", "Gift", "Others"
]

CATEGORIES = INCOME_CATEGORIES + EXPENSE_CATEGORIES

# The category you pick decides if a transaction is Income or Expense
CATEGORY_TYPE = {c: 'Income' for c in INCOME_CATEGORIES}
CATEGORY_TYPE.update({c: 'Expense' for c in EXPENSE_CATEGORIES})

# Set to True to make previous months view-only (no add, edit or delete there)
LOCK_PAST_MONTHS = False

# Every income is split automatically. SAVINGS_PERCENT goes to the savings
# fund (for your goals), EMERGENCY_PERCENT goes to the emergency fund, and the
# rest is your spendable money. Expenses are taken from the spendable part.
SAVINGS_PERCENT = 10
EMERGENCY_PERCENT = 10


# ---------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            cursorclass=DictCursor,
        )
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def query_one(sql, params=()):
    with get_db().cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()


def query_all(sql, params=()):
    with get_db().cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def execute(sql, params=()):
    """Run INSERT / UPDATE / DELETE. Returns the id of a new row (INSERT)."""

    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(sql, params)
        last_id = cursor.lastrowid
    db.commit()
    return last_id


def normalize_categories(cursor):
    """Older rows may use a category that does not match their type
    (for example Income with the category 'Housing'). Fix them once so the
    single category dropdown and the filters stay consistent."""

    for table in ('transactions', 'recurring_transactions'):

        cursor.execute(
            f"UPDATE {table} SET category = 'Gift received' "
            "WHERE type = 'Income' AND category = 'Gift'"
        )

        marks = ", ".join(["%s"] * len(INCOME_CATEGORIES))
        cursor.execute(
            f"UPDATE {table} SET category = 'Other income' "
            f"WHERE type = 'Income' AND category NOT IN ({marks})",
            tuple(INCOME_CATEGORIES)
        )

        marks = ", ".join(["%s"] * len(EXPENSE_CATEGORIES))
        cursor.execute(
            f"UPDATE {table} SET category = 'Others' "
            f"WHERE type = 'Expense' AND category NOT IN ({marks})",
            tuple(EXPENSE_CATEGORIES)
        )


def init_db():
    """Create the required tables inside the existing database."""

    connection = pymysql.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME,
        charset="utf8mb4",
    )

    try:
        with connection.cursor() as cursor:

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    full_name VARCHAR(100) NOT NULL,
                    email VARCHAR(150) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    type ENUM('Income', 'Expense') NOT NULL,
                    title VARCHAR(150) NOT NULL,
                    amount DECIMAL(12, 2) NOT NULL,
                    category VARCHAR(50) NOT NULL,
                    transaction_date DATE NOT NULL,
                    priority VARCHAR(10) NOT NULL DEFAULT '-',
                    status VARCHAR(10) NOT NULL DEFAULT 'Paid',
                    due_date DATE NULL,
                    description TEXT NULL,
                    recurring_id INT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT fk_transactions_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS budgets (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    month CHAR(7) NOT NULL,
                    limit_amount DECIMAL(12, 2) NOT NULL,
                    UNIQUE KEY uq_budget_user_month (user_id, month),
                    CONSTRAINT fk_budgets_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS savings_goals (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    name VARCHAR(100) NOT NULL,
                    target_amount DECIMAL(12, 2) NOT NULL,
                    target_date DATE NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT fk_goals_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS savings_deposits (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    goal_id INT NOT NULL,
                    user_id INT NOT NULL,
                    amount DECIMAL(12, 2) NOT NULL,
                    source VARCHAR(10) NOT NULL DEFAULT 'savings',
                    deposit_date DATE NOT NULL,
                    CONSTRAINT fk_deposits_goal
                        FOREIGN KEY (goal_id) REFERENCES savings_goals(id)
                        ON DELETE CASCADE,
                    CONSTRAINT fk_deposits_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS recurring_transactions (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    type ENUM('Income', 'Expense') NOT NULL,
                    title VARCHAR(150) NOT NULL,
                    amount DECIMAL(12, 2) NOT NULL,
                    category VARCHAR(50) NOT NULL,
                    priority VARCHAR(10) NOT NULL DEFAULT '-',
                    day_of_month TINYINT NOT NULL,
                    description TEXT NULL,
                    active TINYINT(1) NOT NULL DEFAULT 1,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT fk_recurring_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS recurring_runs (
                    recurring_id INT NOT NULL,
                    month CHAR(7) NOT NULL,
                    PRIMARY KEY (recurring_id, month),
                    CONSTRAINT fk_runs_recurring
                        FOREIGN KEY (recurring_id) REFERENCES recurring_transactions(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS emergency_withdrawals (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    amount DECIMAL(12, 2) NOT NULL,
                    reason VARCHAR(150) NOT NULL,
                    withdraw_date DATE NOT NULL,
                    CONSTRAINT fk_emergency_user
                        FOREIGN KEY (user_id) REFERENCES users(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                """
            )

            # Upgrade a database that was created before these columns existed
            cursor.execute("SHOW COLUMNS FROM transactions LIKE 'status'")
            if cursor.fetchone() is None:
                cursor.execute(
                    "ALTER TABLE transactions "
                    "ADD COLUMN status VARCHAR(10) NOT NULL DEFAULT 'Paid' AFTER priority"
                )

            cursor.execute("SHOW COLUMNS FROM transactions LIKE 'recurring_id'")
            if cursor.fetchone() is None:
                cursor.execute(
                    "ALTER TABLE transactions ADD COLUMN recurring_id INT NULL"
                )

            # Older goal deposits all came from the savings fund
            cursor.execute("SHOW COLUMNS FROM savings_deposits LIKE 'source'")
            if cursor.fetchone() is None:
                cursor.execute(
                    "ALTER TABLE savings_deposits "
                    "ADD COLUMN source VARCHAR(10) NOT NULL DEFAULT 'savings' AFTER amount"
                )

            normalize_categories(cursor)

        connection.commit()

    finally:
        connection.close()


def clean_transaction(row):
    """Convert MySQL values (date, Decimal) into template-friendly values."""

    item = dict(row)

    for key in ("transaction_date", "due_date"):
        value = item.get(key)
        item[key] = value.isoformat() if isinstance(value, date) else (value or "")

    if isinstance(item.get("amount"), Decimal):
        item["amount"] = float(item["amount"])

    return item


# ---------------------------------------------------------------
# Login protection
# ---------------------------------------------------------------
def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))

        # Add this month's recurring transactions (rent, bills...) when due
        ensure_recurring(session["user_id"])

        return view(*args, **kwargs)
    return wrapped_view


# Priority Scheduling Algorithm
def schedule_expenses(expenses):

    priority_order = {
        "High": 1,
        "Medium": 2,
        "Low": 3
    }

    scheduled_expenses = sorted(
        enumerate(expenses),
        key=lambda item: (
            priority_order.get(item[1]["priority"], 4),
            item[1]["due_date"] or "9999-12-31",
            item[0]
        )
    )

    return [
        expense
        for index, expense in scheduled_expenses
    ]


# ---------------------------------------------------------------
# Home / Register
# ---------------------------------------------------------------
@app.route('/')
def home():
    """The homepage. From here you go to register, log in or the dashboard."""

    return render_template(
        'home.html',
        logged_in='user_id' in session
    )


@app.route('/register', methods=['GET', 'POST'])
def register():

    if "user_id" in session:
        return redirect(url_for('dashboard'))

    if request.method == 'GET':
        return render_template('register.html')

    full_name = request.form.get('full_name', '').strip()
    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')
    confirm_password = request.form.get('confirm_password', '')

    def show_error(message):
        flash(message, "error")
        return render_template(
            'register.html',
            full_name=full_name,
            email=email
        ), 400

    # Validation
    if not full_name or not email or not password or not confirm_password:
        return show_error("Please fill in all fields.")

    if len(full_name) < 2:
        return show_error("Please enter your full name.")

    if not EMAIL_PATTERN.match(email):
        return show_error("Please enter a valid email address.")

    if len(password) < 8:
        return show_error("Password must be at least 8 characters.")

    if password != confirm_password:
        return show_error("Passwords do not match.")

    existing_user = query_one(
        "SELECT id FROM users WHERE email = %s", (email,)
    )

    if existing_user:
        return show_error("An account with this email already exists. Please log in.")

    # Save user with hashed password
    try:
        execute(
            "INSERT INTO users (full_name, email, password_hash) VALUES (%s, %s, %s)",
            (full_name, email, generate_password_hash(password))
        )
    except pymysql.err.IntegrityError:
        return show_error("An account with this email already exists. Please log in.")

    flash("Account created successfully. Please log in.", "success")
    return redirect(url_for('login'))


# ---------------------------------------------------------------
# Login / Logout
# ---------------------------------------------------------------
@app.route('/login', methods=['GET', 'POST'])
def login():

    if "user_id" in session:
        return redirect(url_for('dashboard'))

    if request.method == 'GET':
        return render_template('login.html')

    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')

    if not email or not password:
        flash("Please enter your email and password.", "error")
        return render_template('login.html', email=email), 400

    user = query_one("SELECT * FROM users WHERE email = %s", (email,))

    if user is None or not check_password_hash(user["password_hash"], password):
        flash("Incorrect email or password.", "error")
        return render_template('login.html', email=email), 401

    # Start session
    session.clear()
    session["user_id"] = user["id"]
    session["user_name"] = user["full_name"]

    return redirect(url_for('dashboard'))


@app.route('/logout')
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for('login'))


# ---------------------------------------------------------------
# Month helpers
# ---------------------------------------------------------------
def parse_month(value):
    """Turn 'YYYY-MM' into (year, month). Falls back to the current month."""

    today = date.today()

    if value:
        try:
            parsed = datetime.strptime(value, '%Y-%m')
            if 2000 <= parsed.year <= 2100:
                return parsed.year, parsed.month
        except ValueError:
            pass

    return today.year, today.month


def shift_month(year, month, delta):
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def month_range(year, month):
    """First day of the month and first day of the next month."""

    next_year, next_month = shift_month(year, month, 1)
    return date(year, month, 1), date(next_year, next_month, 1)


LOCK_MESSAGE = "Previous months are locked. You can only view them."


def is_locked_date(value):
    """A date is locked when it belongs to a month that has already ended.
    Only used when LOCK_PAST_MONTHS is True."""

    if not LOCK_PAST_MONTHS:
        return False

    if isinstance(value, str):
        value = datetime.strptime(value, '%Y-%m-%d').date()

    today = date.today()
    return (value.year, value.month) < (today.year, today.month)


def month_info(year, month):
    """Everything the templates need to show the month switcher."""

    today = date.today()
    prev_year, prev_month = shift_month(year, month, -1)
    next_year, next_month = shift_month(year, month, 1)

    return {
        'key': f"{year:04d}-{month:02d}",
        'label': date(year, month, 1).strftime('%B %Y'),
        'prev': f"{prev_year:04d}-{prev_month:02d}",
        'next': f"{next_year:04d}-{next_month:02d}",
        'is_current': (year, month) == (today.year, today.month),
        'is_locked': LOCK_PAST_MONTHS and (year, month) < (today.year, today.month)
    }


# ---------------------------------------------------------------
# Budget and savings helpers
# ---------------------------------------------------------------
PRIORITY_RANK = {"Low": 0, "Medium": 1, "High": 2}


def parse_amount(raw):
    """Return a positive amount with 2 decimals, or None if it is invalid."""

    try:
        value = round(float(raw), 2)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(value) or value <= 0 or value >= 10_000_000_000:
        return None

    return value


def month_totals(user_id, year, month):
    """(income, expense) of one month."""

    start, next_start = month_range(year, month)

    rows = query_all(
        """
        SELECT type, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
        GROUP BY type
        """,
        (user_id, start, next_start)
    )

    totals = {row['type']: float(row['total']) for row in rows}
    return totals.get('Income', 0.0), totals.get('Expense', 0.0)


def saved_until(user_id, before_date):
    """Money moved to savings goals before the given date."""

    row = query_one(
        """
        SELECT COALESCE(SUM(amount), 0) AS total
        FROM savings_deposits
        WHERE user_id = %s AND deposit_date < %s
        """,
        (user_id, before_date)
    )

    return float(row['total'])


def saved_in_month(user_id, year, month):
    start, next_start = month_range(year, month)
    return saved_until(user_id, next_start) - saved_until(user_id, start)


def cash_income_expense(user_id, before_date):
    """(income, paid expense) before a date. Unpaid bills are not counted
    here because that money has not left your hands yet."""

    rows = query_all(
        """
        SELECT type, status, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE user_id = %s AND transaction_date < %s
        GROUP BY type, status
        """,
        (user_id, before_date)
    )

    income = 0.0
    paid = 0.0

    for row in rows:
        if row['type'] == 'Income':
            income += float(row['total'])
        elif row['status'] == 'Paid':
            paid += float(row['total'])

    return income, paid


def month_expense_split(user_id, year, month):
    """(paid, unpaid) expense of one month."""

    start, next_start = month_range(year, month)

    rows = query_all(
        """
        SELECT status, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE user_id = %s AND type = 'Expense'
          AND transaction_date >= %s AND transaction_date < %s
        GROUP BY status
        """,
        (user_id, start, next_start)
    )

    totals = {row['status']: float(row['total']) for row in rows}
    return totals.get('Paid', 0.0), totals.get('Unpaid', 0.0)


def emergency_withdrawn_until(user_id, before_date):
    """Money taken out of the emergency fund before the given date."""

    row = query_one(
        """
        SELECT COALESCE(SUM(amount), 0) AS total
        FROM emergency_withdrawals
        WHERE user_id = %s AND withdraw_date < %s
        """,
        (user_id, before_date)
    )

    return float(row['total'])


DEPOSIT_SOURCES = {
    'savings': 'savings fund',
    'emergency': 'emergency fund',
    'balance': 'spendable balance'
}


def deposits_by_source(user_id, before_date):
    """Goal money by where it came from: (savings, emergency, balance)."""

    rows = query_all(
        """
        SELECT source, COALESCE(SUM(amount), 0) AS total
        FROM savings_deposits
        WHERE user_id = %s AND deposit_date < %s
        GROUP BY source
        """,
        (user_id, before_date)
    )

    totals = {row['source']: float(row['total']) for row in rows}

    return (
        totals.get('savings', 0.0),
        totals.get('emergency', 0.0),
        totals.get('balance', 0.0)
    )


def fund_summary(user_id, before_date):
    """How all income up to a date is split.

    Every income is divided automatically:
      - SAVINGS_PERCENT   -> savings fund (used for goals)
      - EMERGENCY_PERCENT -> emergency fund
      - the rest          -> spendable money
    Paid expenses come out of the spendable part only.
    """

    income, paid = cash_income_expense(user_id, before_date)

    savings_total = round(income * SAVINGS_PERCENT / 100, 2)
    emergency_total = round(income * EMERGENCY_PERCENT / 100, 2)
    spendable_income = round(income - savings_total - emergency_total, 2)

    # Money moved into goals leaves the place it came from
    from_savings, from_emergency, from_balance = deposits_by_source(user_id, before_date)
    goals_total = from_savings + from_emergency + from_balance
    withdrawn = emergency_withdrawn_until(user_id, before_date)

    return {
        'income': income,
        'paid': paid,
        'savings_total': savings_total,
        'goals_total': goals_total,
        'savings_free': round(savings_total - from_savings, 2),
        'emergency_total': emergency_total,
        'emergency_withdrawn': withdrawn,
        'emergency_balance': round(emergency_total - withdrawn - from_emergency, 2),
        'spendable_income': spendable_income,
        # Money you can spend: spendable income - paid bills + emergency money you took out
        # - money you put into goals from this balance
        'balance': round(spendable_income - paid + withdrawn - from_balance, 2),
        'from_savings': from_savings,
        'from_emergency': from_emergency,
        'from_balance': from_balance
    }


def current_funds(user_id):
    """fund_summary up to the end of the current month."""

    today = date.today()
    _, next_start = month_range(today.year, today.month)
    return fund_summary(user_id, next_start)


def available_balance(user_id):
    """The spendable balance (income after savings and emergency, minus paid bills)."""

    return current_funds(user_id)['balance']


def get_budget_limit(user_id, month_key):
    row = query_one(
        "SELECT limit_amount FROM budgets WHERE user_id = %s AND month = %s",
        (user_id, month_key)
    )

    return float(row['limit_amount']) if row else None


def budget_status(user_id, year, month):
    """Compare a month's expense with its income and spending limit."""

    key = f"{year:04d}-{month:02d}"
    income, expense = month_totals(user_id, year, month)
    paid, unpaid = month_expense_split(user_id, year, month)
    limit = get_budget_limit(user_id, key)

    # Part of the income that is set aside automatically (savings + emergency)
    spendable = round(income * (100 - SAVINGS_PERCENT - EMERGENCY_PERCENT) / 100, 2)

    # The most the user should spend this month
    if limit is not None:
        cap = min(limit, spendable) if income > 0 else limit
    else:
        cap = spendable

    over_income = expense > income
    over_spendable = expense > spendable
    over_limit = limit is not None and expense > limit
    deficit = max(0.0, expense - cap)

    if cap > 0:
        percent = round(expense / cap * 100, 1)
    else:
        percent = 100.0 if expense > 0 else 0.0

    uses_limit = limit is not None and (income <= 0 or limit <= spendable)
    target_name = "spending limit" if uses_limit else "spendable income"

    if income == 0 and expense == 0:
        level = 'none'
        message = "Add your income and expenses to start tracking this month."

    elif over_income or over_limit or over_spendable:
        level = 'danger'
        parts = []

        if over_income:
            parts.append(
                f"Your expense is ৳ {expense - income:,.2f} more than your income."
            )
        elif over_spendable:
            parts.append(
                f"Your expense is ৳ {expense - spendable:,.2f} more than your spendable income "
                f"(income after {SAVINGS_PERCENT}% savings and {EMERGENCY_PERCENT}% emergency)."
            )

        if over_limit:
            parts.append(
                f"You crossed your spending limit by ৳ {expense - limit:,.2f}."
            )

        message = " ".join(parts)

    elif cap > 0 and expense >= 0.8 * cap:
        level = 'warning'
        message = f"You have already used {percent:.0f}% of your {target_name}."

    else:
        level = 'ok'
        message = f"You are on track. ৳ {cap - expense:,.2f} left to spend."

    return {
        'level': level,
        'message': message,
        'income': income,
        'spendable': spendable,
        'expense': expense,
        'paid': paid,
        'unpaid': unpaid,
        'limit': limit,
        'cap': cap,
        'left': cap - expense,
        'deficit': deficit,
        'percent': percent,
        'target_name': target_name,
        'over_income': over_income,
        'over_limit': over_limit
    }


def cut_suggestions(user_id, year, month, deficit):
    """Pick UNPAID bills that can wait, lowest priority first, until the
    deficit is covered. Paid expenses and High priority bills are never
    suggested: that money is already spent or cannot be skipped."""

    today = date.today()
    start, next_start = month_range(year, month)

    rows = query_all(
        """
        SELECT * FROM transactions
        WHERE user_id = %s AND type = 'Expense' AND status = 'Unpaid'
          AND transaction_date >= %s AND transaction_date < %s
        """,
        (user_id, start, next_start)
    )

    candidates = [clean_transaction(r) for r in rows]
    high_count = sum(1 for c in candidates if c['priority'] == 'High')

    movable = [c for c in candidates if c['priority'] in ('Low', 'Medium')]
    movable.sort(key=lambda c: (
        PRIORITY_RANK[c['priority']], -c['amount'], c['due_date']
    ))

    chosen = []
    covered = 0.0

    for item in movable:
        if covered >= deficit:
            break
        chosen.append(item)
        covered += item['amount']

    return {
        'items': chosen,
        'covered': covered,
        'remaining': max(0.0, deficit - covered),
        'has_movable': bool(movable),
        'high_count': high_count
    }


def ensure_recurring(user_id):
    """Create this month's transaction for every active recurring item.

    - Expenses (rent, internet, tuition) are added as UNPAID with the due day.
    - Income is added when its day arrives.
    - A month is only generated once, even if you delete the result.
    """

    today = date.today()
    month_key = f"{today.year:04d}-{today.month:02d}"
    last_day = calendar.monthrange(today.year, today.month)[1]

    items = query_all(
        "SELECT * FROM recurring_transactions WHERE user_id = %s AND active = 1",
        (user_id,)
    )

    for item in items:

        day = min(int(item['day_of_month']), last_day)
        is_expense = item['type'] == 'Expense'

        # Income is only added once its day has come
        if not is_expense and day > today.day:
            continue

        done = query_one(
            "SELECT recurring_id FROM recurring_runs WHERE recurring_id = %s AND month = %s",
            (item['id'], month_key)
        )

        if done:
            continue

        # The run record is the lock that stops duplicates
        try:
            execute(
                "INSERT INTO recurring_runs (recurring_id, month) VALUES (%s, %s)",
                (item['id'], month_key)
            )
        except pymysql.err.IntegrityError:
            continue

        when = date(today.year, today.month, day)

        execute(
            """
            INSERT INTO transactions
                (user_id, type, title, amount, category, transaction_date,
                 priority, status, due_date, description, recurring_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user_id,
                item['type'],
                item['title'],
                item['amount'],
                item['category'],
                when,
                item['priority'] if is_expense else '-',
                'Unpaid' if is_expense else 'Paid',
                when if is_expense else None,
                item['description'],
                item['id']
            )
        )


def skip_recurring_this_month(recurring_id, day):
    """If the day of the month has already passed, start from next month."""

    today = date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]

    if min(int(day), last_day) < today.day:
        try:
            execute(
                "INSERT INTO recurring_runs (recurring_id, month) VALUES (%s, %s)",
                (recurring_id, f"{today.year:04d}-{today.month:02d}")
            )
        except pymysql.err.IntegrityError:
            pass


def next_recurring_date(day, run_done):
    """The date a recurring item is (or will be) added."""

    today = date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]

    # Not added yet this month: it is added on its day this month
    if not run_done:
        return date(today.year, today.month, min(int(day), last_day))

    # Already handled this month: the next one is next month
    year, month = shift_month(today.year, today.month, 1)
    last_next = calendar.monthrange(year, month)[1]
    return date(year, month, min(int(day), last_next))


def safe_back(default):
    """Return to the page the user came from (only inside /transactions)."""

    target = request.form.get('back', '')

    if target.startswith('/transactions') and not target.startswith('//'):
        return target

    return default


def flash_budget_warning(user_id, transaction_date):
    """After an expense is saved, warn if its month is over budget."""

    year, month = parse_month(transaction_date[:7])
    status = budget_status(user_id, year, month)

    if status['level'] in ('danger', 'warning'):
        flash(
            status['message'] + " Open the Budget page to see what you can do.",
            "warning"
        )


def average_monthly_savings(user_id):
    """About how much is added to the savings fund each month
    (average of the last 3 months that had income)."""

    today = date.today()
    values = []

    for back in range(3):
        year, month = shift_month(today.year, today.month, -back)
        income, _ = month_totals(user_id, year, month)

        if income > 0:
            values.append(round(income * SAVINGS_PERCENT / 100, 2))

    return sum(values) / len(values) if values else 0.0


def load_goals(user_id):
    """Savings goals with progress numbers. Returns (goals, surplus)."""

    rows = query_all(
        """
        SELECT g.*,
               (SELECT COALESCE(SUM(d.amount), 0)
                FROM savings_deposits d WHERE d.goal_id = g.id) AS saved
        FROM savings_goals g
        WHERE g.user_id = %s
        ORDER BY g.created_at DESC, g.id DESC
        """,
        (user_id,)
    )

    surplus = average_monthly_savings(user_id)
    today = date.today()
    goals = []

    for row in rows:
        target = float(row['target_amount'])
        saved = float(row['saved'])
        remaining = max(0.0, target - saved)
        reached = saved >= target - 0.005
        target_date = row['target_date']

        months_left = None
        need_per_month = None
        overdue = False

        if target_date and not reached:
            if target_date < today:
                overdue = True
            else:
                months_left = max(1, math.ceil((target_date - today).days / 30.4375))
                need_per_month = remaining / months_left

        est_months = None
        if not reached and surplus > 0:
            est_months = math.ceil(remaining / surplus)

        goals.append({
            'id': row['id'],
            'name': row['name'],
            'target': target,
            'saved': saved,
            'remaining': remaining,
            'percent': min(100.0, round(saved / target * 100, 1)) if target > 0 else 0.0,
            'reached': reached,
            'target_date': target_date.isoformat() if target_date else '',
            'months_left': months_left,
            'need_per_month': need_per_month,
            'overdue': overdue,
            'est_months': est_months
        })

    return goals, surplus


# ---------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------
ALLOWED_RANGES = (1, 2, 3, 6, 12)


def parse_range(value):
    """How many months the dashboard shows (1, 2, 3, 6 or 12)."""

    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1

    return number if number in ALLOWED_RANGES else 1


def get_dashboard_data(user_id, year, month, range_months=1):
    """Collect every number and chart value the dashboard needs.

    range_months = 1 shows only the selected month (charts day by day).
    A bigger number shows that many months ending at the selected month
    (charts month by month)."""

    today = date.today()

    start_year, start_month = shift_month(year, month, -(range_months - 1))
    range_start = date(start_year, start_month, 1)
    month_start = date(year, month, 1)
    _, next_start = month_range(year, month)

    if range_months == 1:
        range_label = month_start.strftime('%B %Y')
    else:
        range_label = "{} to {}".format(
            range_start.strftime('%b %Y'), month_start.strftime('%b %Y')
        )

    # ---- Totals for the chosen period ----
    rows = query_all(
        """
        SELECT type, status, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
        GROUP BY type, status
        """,
        (user_id, range_start, next_start)
    )

    period_income = 0.0
    paid_period = 0.0
    unpaid_period = 0.0

    for row in rows:
        if row['type'] == 'Income':
            period_income += float(row['total'])
        elif row['status'] == 'Unpaid':
            unpaid_period += float(row['total'])
        else:
            paid_period += float(row['total'])

    period_expense = paid_period + unpaid_period

    savings_rate = 0.0
    if period_income > 0:
        savings_rate = round((period_income - period_expense) / period_income * 100, 1)

    # ---- Funds: every income is split automatically (up to the selected month) ----
    funds = fund_summary(user_id, next_start)
    balance = funds['balance']
    saved_total = funds['goals_total']

    # The budget alert is always about the selected month
    status = budget_status(user_id, year, month)

    # ---- Income vs expense chart ----
    if range_months == 1:

        # One month: day by day
        last_day = calendar.monthrange(year, month)[1]

        rows = query_all(
            """
            SELECT DAY(transaction_date) AS d, type, SUM(amount) AS total
            FROM transactions
            WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
            GROUP BY d, type
            """,
            (user_id, month_start, next_start)
        )

        by_day = {(r['d'], r['type']): float(r['total']) for r in rows}

        days = list(range(1, last_day + 1))
        trend_income = [by_day.get((d, 'Income'), 0.0) for d in days]
        trend_expense = [by_day.get((d, 'Expense'), 0.0) for d in days]

        # Running "income minus expense". Days still to come are left empty.
        is_this_month = (year, month) == (today.year, today.month)
        running = 0.0
        trend_net = []

        for index, d in enumerate(days):
            running += trend_income[index] - trend_expense[index]
            trend_net.append(None if (is_this_month and d > today.day) else round(running, 2))

        trend = {
            'mode': 'daily',
            'labels': [str(d) for d in days],
            'income': trend_income,
            'expense': trend_expense,
            'net': trend_net
        }

    else:

        # Several months: month by month
        months = [shift_month(year, month, -back) for back in range(range_months - 1, -1, -1)]

        rows = query_all(
            """
            SELECT YEAR(transaction_date) AS y, MONTH(transaction_date) AS m,
                   type, SUM(amount) AS total
            FROM transactions
            WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
            GROUP BY y, m, type
            """,
            (user_id, range_start, next_start)
        )

        monthly = {(r['y'], r['m'], r['type']): float(r['total']) for r in rows}

        trend_income = [monthly.get((y, m, 'Income'), 0.0) for y, m in months]
        trend_expense = [monthly.get((y, m, 'Expense'), 0.0) for y, m in months]

        trend = {
            'mode': 'monthly',
            'labels': [date(y, m, 1).strftime('%b %Y') for y, m in months],
            'income': trend_income,
            'expense': trend_expense,
            'net': [round(i - e, 2) for i, e in zip(trend_income, trend_expense)]
        }

    # ---- Expense by category (chosen period) ----
    rows = query_all(
        """
        SELECT category, SUM(amount) AS total
        FROM transactions
        WHERE user_id = %s AND type = 'Expense'
          AND transaction_date >= %s AND transaction_date < %s
        GROUP BY category
        ORDER BY total DESC
        """,
        (user_id, range_start, next_start)
    )

    category_labels = [r['category'] for r in rows]
    category_values = [float(r['total']) for r in rows]

    # ---- Expense by priority (chosen period) ----
    rows = query_all(
        """
        SELECT priority, SUM(amount) AS total
        FROM transactions
        WHERE user_id = %s AND type = 'Expense'
          AND transaction_date >= %s AND transaction_date < %s
        GROUP BY priority
        """,
        (user_id, range_start, next_start)
    )

    priority_map = {r['priority']: float(r['total']) for r in rows}
    priority_values = [
        priority_map.get('High', 0.0),
        priority_map.get('Medium', 0.0),
        priority_map.get('Low', 0.0)
    ]

    # ---- Unpaid bills due up to the end of the selected month (by priority) ----
    upcoming_rows = query_all(
        """
        SELECT * FROM transactions
        WHERE user_id = %s AND type = 'Expense' AND status = 'Unpaid'
          AND due_date < %s
        ORDER BY id ASC
        """,
        (user_id, next_start)
    )

    upcoming = schedule_expenses([clean_transaction(r) for r in upcoming_rows])[:5]

    for item in upcoming:
        due = datetime.strptime(item['due_date'], '%Y-%m-%d').date()
        item['days_left'] = (due - today).days

    # ---- Recent transactions (chosen period) ----
    recent_rows = query_all(
        """
        SELECT * FROM transactions
        WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
        ORDER BY transaction_date DESC, id DESC
        LIMIT 5
        """,
        (user_id, range_start, next_start)
    )

    recent = [clean_transaction(r) for r in recent_rows]

    return {
        'month': month_info(year, month),
        'range': range_months,
        'range_label': range_label,
        'total_income': period_income,
        'total_expense': period_expense,
        'balance': balance,
        'saved_total': saved_total,
        'savings_fund': funds['savings_total'],
        'savings_free': funds['savings_free'],
        'emergency_fund': funds['emergency_balance'],
        'unpaid': unpaid_period,
        'paid': paid_period,
        'savings_rate': savings_rate,
        'alert': {'level': status['level'], 'message': status['message']},
        'trend': trend,
        'categories': {
            'labels': category_labels,
            'values': category_values
        },
        'priority': {
            'labels': ['High', 'Medium', 'Low'],
            'values': priority_values
        },
        'upcoming': [
            {
                'title': i['title'],
                'amount': i['amount'],
                'priority': i['priority'],
                'due_date': i['due_date'],
                'days_left': i['days_left']
            }
            for i in upcoming
        ],
        'recent': [
            {
                'title': i['title'],
                'category': i['category'],
                'amount': i['amount'],
                'type': i['type'],
                'transaction_date': i['transaction_date']
            }
            for i in recent
        ],
        'updated_at': datetime.now().strftime('%H:%M:%S')
    }


@app.route('/dashboard')
@login_required
def dashboard():

    year, month = parse_month(request.args.get('month'))
    range_months = parse_range(request.args.get('range'))

    data = get_dashboard_data(session['user_id'], year, month, range_months)

    hour = datetime.now().hour
    if hour < 12:
        greeting = "Good morning"
    elif hour < 18:
        greeting = "Good afternoon"
    else:
        greeting = "Good evening"

    first_name = (session.get('user_name') or 'there').split(' ')[0]

    return render_template(
        'dashboard.html',
        active='dashboard',
        greeting=greeting,
        first_name=first_name,
        month=data['month'],
        range_months=range_months,
        range_label=data['range_label'],
        total_income=data['total_income'],
        total_expense=data['total_expense'],
        balance=data['balance'],
        savings_rate=data['savings_rate'],
        unpaid=data['unpaid'],
        saved_total=data['saved_total'],
        savings_fund=data['savings_fund'],
        savings_free=data['savings_free'],
        emergency_fund=data['emergency_fund'],
        savings_percent=SAVINGS_PERCENT,
        emergency_percent=EMERGENCY_PERCENT
    )


@app.route('/api/dashboard-data')
def dashboard_data():
    """JSON used by the dashboard to refresh itself in real time."""

    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401

    year, month = parse_month(request.args.get('month'))
    range_months = parse_range(request.args.get('range'))

    response = jsonify(
        get_dashboard_data(session['user_id'], year, month, range_months)
    )
    response.headers['Cache-Control'] = 'no-store'
    return response


# ---------------------------------------------------------------
# Transactions (add / edit / delete)
# ---------------------------------------------------------------
def parse_transaction_form(form):
    """Validate the transaction form.
    Returns (data, error). If error is not None, data is None."""

    category = form.get('category', '').strip()
    transaction_type = CATEGORY_TYPE.get(category, '')
    title = form.get('title', '').strip()
    amount = form.get('amount', '').strip()
    transaction_date = form.get('transaction_date', '').strip()
    priority = form.get('priority', '').strip()
    due_date = form.get('due_date', '').strip()
    description = form.get('description', '').strip()
    status = form.get('status', 'Paid').strip() or 'Paid'

    # The category decides Income or Expense
    if transaction_type not in ['Income', 'Expense']:
        return None, "Please choose a category."

    # Validate common fields
    if not title or not amount or not category:
        return None, "Please fill in all required fields."

    if len(title) > 150:
        return None, "Title is too long (maximum 150 characters)."

    # Validate amount
    try:
        amount = round(float(amount), 2)

        if not math.isfinite(amount) or amount <= 0:
            return None, "Amount must be greater than zero."

        if amount >= 10_000_000_000:
            return None, "Amount is too large."

    except ValueError:
        return None, "Invalid amount."

    # Validate transaction date
    if not transaction_date:
        return None, "Please select transaction date."

    try:
        datetime.strptime(transaction_date, '%Y-%m-%d')
    except ValueError:
        return None, "Invalid transaction date."

    # Income validation
    if transaction_type == 'Income':

        priority = '-'
        status = 'Paid'
        due_date = None

    # Expense validation
    else:

        if priority not in ['High', 'Medium', 'Low']:
            return None, "Please select a valid priority."

        if status not in ['Paid', 'Unpaid']:
            return None, "Please choose Paid or Unpaid."

        if status == 'Unpaid' and not due_date:
            return None, "Please select a due date for an unpaid expense."

        if due_date:
            try:
                datetime.strptime(due_date, '%Y-%m-%d')
            except ValueError:
                return None, "Invalid due date."
        else:
            # A paid expense does not need a due date
            due_date = transaction_date

    return {
        'type': transaction_type,
        'title': title,
        'amount': amount,
        'category': category,
        'transaction_date': transaction_date,
        'priority': priority,
        'status': status,
        'due_date': due_date,
        'description': description
    }, None


# ---------------------------------------------------------------
# Search, filter and sort
# ---------------------------------------------------------------
SORT_OPTIONS = {
    'schedule': 'Unpaid first, by priority',
    'newest': 'Newest first',
    'oldest': 'Oldest first',
    'amount_high': 'Amount: high to low',
    'amount_low': 'Amount: low to high'
}

PER_PAGE = 15


def parse_filters(args):
    """Read the search form. Only valid, non-empty values are kept."""

    f = {}

    q = args.get('q', '').strip()[:100]
    if q:
        f['q'] = q

    # One dropdown: a category, or "type:Income" / "type:Expense"
    category = args.get('category', '')

    if category in ('type:Income', 'type:Expense'):
        f['type'] = category.split(':')[1]
    elif category in CATEGORY_TYPE:
        f['category'] = category

    if 'type' not in f and args.get('type') in ('Income', 'Expense'):
        f['type'] = args.get('type')

    if args.get('status') in ('Paid', 'Unpaid'):
        f['status'] = args.get('status')

    if args.get('priority') in ('High', 'Medium', 'Low'):
        f['priority'] = args.get('priority')

    if args.get('scope') == 'all':
        f['scope'] = 'all'

    for key in ('date_from', 'date_to'):
        value = args.get(key, '').strip()
        if value:
            try:
                datetime.strptime(value, '%Y-%m-%d')
                f[key] = value
            except ValueError:
                pass

    if 'date_from' in f and 'date_to' in f and f['date_from'] > f['date_to']:
        f['date_from'], f['date_to'] = f['date_to'], f['date_from']

    for key in ('min_amount', 'max_amount'):
        raw = args.get(key, '').strip()
        if raw:
            try:
                number = float(raw)
                if math.isfinite(number) and number >= 0:
                    f[key] = raw
            except ValueError:
                pass

    sort = args.get('sort', '')
    if sort in SORT_OPTIONS and sort != 'schedule':
        f['sort'] = sort

    return f


def period_mode(f):
    """'range' (dates chosen), 'all' (all time) or 'month'."""

    if 'date_from' in f or 'date_to' in f:
        return 'range'

    return 'all' if f.get('scope') == 'all' else 'month'


def fetch_transactions(user_id, f, year, month):
    """All of the user's transactions that match the filters."""

    where = ["user_id = %s"]
    params = [user_id]

    mode = period_mode(f)

    if mode == 'range':
        if 'date_from' in f:
            where.append("transaction_date >= %s")
            params.append(f['date_from'])
        if 'date_to' in f:
            where.append("transaction_date <= %s")
            params.append(f['date_to'])

    elif mode == 'month':
        start, next_start = month_range(year, month)
        where.append("transaction_date >= %s AND transaction_date < %s")
        params += [start, next_start]

    if 'q' in f:
        like = "%" + f['q'] + "%"
        where.append("(title LIKE %s OR category LIKE %s OR description LIKE %s)")
        params += [like, like, like]

    # Column names come from this fixed list, never from the user
    for key in ('type', 'category', 'status', 'priority'):
        if key in f:
            where.append(key + " = %s")
            params.append(f[key])

    if 'min_amount' in f:
        where.append("amount >= %s")
        params.append(float(f['min_amount']))

    if 'max_amount' in f:
        where.append("amount <= %s")
        params.append(float(f['max_amount']))

    rows = query_all(
        "SELECT * FROM transactions WHERE " + " AND ".join(where),
        tuple(params)
    )

    today = date.today().isoformat()
    items = []

    for row in rows:
        item = clean_transaction(row)
        item['locked'] = is_locked_date(item['transaction_date'])
        item['overdue'] = (
            item['type'] == 'Expense'
            and item['status'] == 'Unpaid'
            and bool(item['due_date'])
            and item['due_date'] < today
        )
        items.append(item)

    return items


def sort_transactions(items, mode):

    def by_date(item):
        return (item['transaction_date'], item['id'])

    if mode == 'newest':
        return sorted(items, key=by_date, reverse=True)

    if mode == 'oldest':
        return sorted(items, key=by_date)

    if mode == 'amount_high':
        return sorted(items, key=lambda i: i['amount'], reverse=True)

    if mode == 'amount_low':
        return sorted(items, key=lambda i: i['amount'])

    # Default: unpaid bills first (priority scheduling), then income, then paid
    unpaid = schedule_expenses([
        i for i in items if i['type'] == 'Expense' and i['status'] == 'Unpaid'
    ])
    income = sorted([i for i in items if i['type'] == 'Income'], key=by_date, reverse=True)
    paid = sorted(
        [i for i in items if i['type'] == 'Expense' and i['status'] == 'Paid'],
        key=by_date, reverse=True
    )

    return unpaid + income + paid


def summarize(items):
    income = sum(i['amount'] for i in items if i['type'] == 'Income')
    paid = sum(i['amount'] for i in items if i['type'] == 'Expense' and i['status'] == 'Paid')
    unpaid = sum(i['amount'] for i in items if i['type'] == 'Expense' and i['status'] == 'Unpaid')

    return {
        'count': len(items),
        'income': income,
        'paid': paid,
        'unpaid': unpaid,
        'expense': paid + unpaid
    }


def describe_period(f, info):
    mode = period_mode(f)

    if mode == 'all':
        return "All time"

    if mode == 'range':
        return "From {} to {}".format(
            f.get('date_from', 'the beginning'),
            f.get('date_to', 'today')
        )

    return info['label']


def describe_filters(f):
    parts = []

    if 'q' in f:
        parts.append("Search: " + f['q'])
    if 'type' in f:
        parts.append("Type: " + f['type'])
    if 'category' in f:
        parts.append("Category: " + f['category'])
    if 'status' in f:
        parts.append("Status: " + f['status'])
    if 'priority' in f:
        parts.append("Priority: " + f['priority'])
    if 'min_amount' in f:
        parts.append("Min amount: " + f['min_amount'])
    if 'max_amount' in f:
        parts.append("Max amount: " + f['max_amount'])

    return parts


def render_transactions_page(edit_item=None, month_value=None):
    """The transactions page: month switcher, search, filters, results."""

    f = parse_filters(request.args)
    year, month = parse_month(month_value)
    info = month_info(year, month)
    mode = period_mode(f)

    items = fetch_transactions(session['user_id'], f, year, month)
    summary = summarize(items)
    items = sort_transactions(items, f.get('sort', 'schedule'))

    # Pagination
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1

    total_pages = max(1, math.ceil(len(items) / PER_PAGE))
    page = min(max(1, page), total_pages)
    page_items = items[(page - 1) * PER_PAGE: page * PER_PAGE]

    today = date.today()
    start, next_start = month_range(year, month)
    default_date = today if start <= today < next_start else start

    base_params = dict(f)
    base_params['month'] = info['key']

    def tx_url(**changes):
        """Link to this page with the same filters, plus some changes."""
        params = {**base_params, **changes}
        params = {k: v for k, v in params.items() if v not in (None, '')}
        return url_for('transactions', **params)

    return render_template(
        'transactions.html',
        active='transactions',
        transactions=page_items,
        summary=summary,
        edit_item=edit_item,
        month=info,
        default_date=default_date.isoformat(),
        filters=f,
        mode=mode,
        has_filters=bool(set(f) - {'scope', 'sort'}) or f.get('scope') == 'all',
        tx_url=tx_url,
        export_url=url_for('export_transactions', **base_params),
        page=page,
        total_pages=total_pages,
        total_count=len(items),
        categories=CATEGORIES,
        income_categories=INCOME_CATEGORIES,
        expense_categories=EXPENSE_CATEGORIES,
        sort_options=SORT_OPTIONS,
        show_form=not (mode == 'month' and info['is_locked']),
        back_url=request.full_path.rstrip('?')
    )


# ---------------------------------------------------------------
# Transactions (add / edit / delete / mark paid)
# ---------------------------------------------------------------
@app.route('/transactions', methods=['GET', 'POST'])
@login_required
def transactions():

    if request.method == 'POST':

        data, error = parse_transaction_form(request.form)

        if error:
            flash(error, "error")
            return redirect(url_for('transactions', month=request.args.get('month')))

        # Previous months are closed
        if is_locked_date(data['transaction_date']):
            flash(LOCK_MESSAGE, "error")
            return redirect(url_for('transactions', month=request.args.get('month')))

        # Save transaction in MySQL (linked to the logged-in user)
        execute(
            """
            INSERT INTO transactions
                (user_id, type, title, amount, category, transaction_date,
                 priority, status, due_date, description)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                session['user_id'],
                data['type'],
                data['title'],
                data['amount'],
                data['category'],
                data['transaction_date'],
                data['priority'],
                data['status'],
                data['due_date'],
                data['description']
            )
        )

        flash("Transaction added successfully.", "success")

        if data['type'] == 'Expense':
            flash_budget_warning(session['user_id'], data['transaction_date'])

        # Show the month the transaction belongs to
        return redirect(url_for('transactions', month=data['transaction_date'][:7]))

    return render_transactions_page(month_value=request.args.get('month'))


@app.route('/transactions/<int:transaction_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_transaction(transaction_id):

    # Only the owner can edit a transaction
    row = query_one(
        "SELECT * FROM transactions WHERE id = %s AND user_id = %s",
        (transaction_id, session['user_id'])
    )

    if row is None:
        flash("Transaction not found.", "error")
        return redirect(url_for('transactions'))

    # Transactions of previous months are view-only
    if is_locked_date(row['transaction_date']):
        flash(LOCK_MESSAGE, "error")
        return redirect(url_for(
            'transactions',
            month=row['transaction_date'].strftime('%Y-%m')
        ))

    if request.method == 'POST':

        data, error = parse_transaction_form(request.form)

        if error:
            flash(error, "error")
            return redirect(url_for(
                'edit_transaction',
                transaction_id=transaction_id,
                month=request.args.get('month')
            ))

        # A transaction cannot be moved into a previous month
        if is_locked_date(data['transaction_date']):
            flash(LOCK_MESSAGE, "error")
            return redirect(url_for(
                'edit_transaction',
                transaction_id=transaction_id,
                month=request.args.get('month')
            ))

        execute(
            """
            UPDATE transactions
            SET type = %s, title = %s, amount = %s, category = %s,
                transaction_date = %s, priority = %s, status = %s,
                due_date = %s, description = %s
            WHERE id = %s AND user_id = %s
            """,
            (
                data['type'],
                data['title'],
                data['amount'],
                data['category'],
                data['transaction_date'],
                data['priority'],
                data['status'],
                data['due_date'],
                data['description'],
                transaction_id,
                session['user_id']
            )
        )

        flash("Transaction updated successfully.", "success")

        if data['type'] == 'Expense':
            flash_budget_warning(session['user_id'], data['transaction_date'])

        return redirect(url_for('transactions', month=data['transaction_date'][:7]))

    # Show the month the user came from (or the month of this transaction)
    month_value = request.args.get('month') or row['transaction_date'].strftime('%Y-%m')

    return render_transactions_page(
        edit_item=clean_transaction(row),
        month_value=month_value
    )


@app.route('/transactions/<int:transaction_id>/delete', methods=['POST'])
@login_required
def delete_transaction(transaction_id):

    year, month = parse_month(request.form.get('month'))
    back = safe_back(url_for('transactions', month=f"{year:04d}-{month:02d}"))

    # Only the owner can delete a transaction
    row = query_one(
        "SELECT transaction_date FROM transactions WHERE id = %s AND user_id = %s",
        (transaction_id, session['user_id'])
    )

    if row is None:
        flash("Transaction not found.", "error")
        return redirect(back)

    # Transactions of previous months are view-only
    if is_locked_date(row['transaction_date']):
        flash(LOCK_MESSAGE, "error")
        return redirect(back)

    execute(
        "DELETE FROM transactions WHERE id = %s AND user_id = %s",
        (transaction_id, session['user_id'])
    )

    flash("Transaction deleted.", "success")
    return redirect(back)


@app.route('/transactions/<int:transaction_id>/paid', methods=['POST'])
@login_required
def mark_paid(transaction_id):
    """Mark an unpaid bill as paid. Allowed in any month, because paying a
    bill does not change what the month's totals say."""

    back = safe_back(url_for('transactions'))

    row = query_one(
        "SELECT type, status FROM transactions WHERE id = %s AND user_id = %s",
        (transaction_id, session['user_id'])
    )

    if row is None:
        flash("Transaction not found.", "error")
        return redirect(back)

    if row['type'] != 'Expense' or row['status'] == 'Paid':
        flash("This expense is already paid.", "error")
        return redirect(back)

    execute(
        "UPDATE transactions SET status = 'Paid' WHERE id = %s AND user_id = %s",
        (transaction_id, session['user_id'])
    )

    flash("Marked as paid. It is now taken out of your balance.", "success")
    return redirect(back)


# ---------------------------------------------------------------
# Export to PDF
# ---------------------------------------------------------------
def pdf_text(value):
    """Safe text for the PDF's built-in font (Latin letters and numbers)."""

    text = str(value if value is not None else '')
    return xml_escape(text.encode('latin-1', 'replace').decode('latin-1'))


def build_transactions_pdf(items, summary, user_name, period_text, filter_texts):

    buffer = BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=14 * mm, bottomMargin=16 * mm,
        title="SmartMoney Hub - Transaction history",
        author="SmartMoney Hub"
    )

    brand = colors.HexColor('#0b7a5a')
    ink = colors.HexColor('#12231d')
    muted = colors.HexColor('#5f7169')
    line = colors.HexColor('#dfe7e2')
    mint = colors.HexColor('#eef6f2')

    title_style = ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=20, textColor=brand, leading=24)
    sub_style = ParagraphStyle('s', fontName='Helvetica-Bold', fontSize=12, textColor=ink, leading=16)
    small = ParagraphStyle('sm', fontName='Helvetica', fontSize=9, textColor=muted, leading=13)
    cell = ParagraphStyle('c', fontName='Helvetica', fontSize=8.5, textColor=ink, leading=11)
    cell_bold = ParagraphStyle('cb', parent=cell, fontName='Helvetica-Bold')
    head = ParagraphStyle('h', fontName='Helvetica-Bold', fontSize=8.5, textColor=colors.white, leading=11)
    amount_style = ParagraphStyle('a', parent=cell, alignment=TA_RIGHT)
    head_right = ParagraphStyle('hr', parent=head, alignment=TA_RIGHT)
    big = ParagraphStyle('b', fontName='Helvetica-Bold', fontSize=13, textColor=ink, leading=17)

    def money_text(value):
        return "BDT {:,.2f}".format(value)

    story = [
        Paragraph("SmartMoney Hub", title_style),
        Paragraph("Transaction history", sub_style),
        Spacer(1, 3),
        Paragraph(
            "{} &nbsp;|&nbsp; Generated {}".format(
                pdf_text(user_name),
                datetime.now().strftime('%d %b %Y, %H:%M')
            ),
            small
        ),
        Paragraph("Period: " + pdf_text(period_text), small),
    ]

    if filter_texts:
        story.append(Paragraph("Filters: " + pdf_text(" | ".join(filter_texts)), small))

    story.append(Spacer(1, 8))

    # Summary boxes
    labels = ["Transactions", "Income", "Expense (paid)", "Expense (unpaid)"]
    values = [
        str(summary['count']),
        money_text(summary['income']),
        money_text(summary['paid']),
        money_text(summary['unpaid'])
    ]

    summary_table = Table(
        [
            [Paragraph(x, small) for x in labels],
            [Paragraph(x, big) for x in values]
        ],
        colWidths=[doc.width / 4.0] * 4
    )
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), mint),
        ('BOX', (0, 0), (-1, -1), 0.5, line),
        ('LINEAFTER', (0, 0), (-2, -1), 0.5, line),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, 0), 8),
        ('BOTTOMPADDING', (0, 1), (-1, 1), 8),
    ]))

    story += [summary_table, Spacer(1, 12)]

    if not items:
        story.append(Paragraph("No transactions match these filters.", small))
    else:
        data = [[
            Paragraph("Date", head), Paragraph("Title", head), Paragraph("Category", head),
            Paragraph("Type", head), Paragraph("Status", head), Paragraph("Priority", head),
            Paragraph("Due date", head), Paragraph("Amount", head_right)
        ]]

        for item in items:
            is_income = item['type'] == 'Income'
            color = '#067647' if is_income else '#b42318'
            sign = '+' if is_income else '-'

            title = pdf_text(item['title'])
            if item.get('recurring_id'):
                title += ' <font color="#5f7169" size="7">(recurring)</font>'

            status = item['status'] if not is_income else '-'
            if item.get('overdue'):
                status = 'Unpaid (overdue)'

            data.append([
                Paragraph(pdf_text(item['transaction_date']), cell),
                Paragraph(title, cell_bold),
                Paragraph(pdf_text(item['category']), cell),
                Paragraph(pdf_text(item['type']), cell),
                Paragraph(pdf_text(status), cell),
                Paragraph(pdf_text(item['priority']), cell),
                Paragraph(pdf_text(item['due_date'] or '-'), cell),
                Paragraph(
                    '<font color="{}">{} {}</font>'.format(color, sign, money_text(item['amount'])),
                    amount_style
                )
            ])

        widths = [24, 68, 34, 20, 30, 20, 24, 38]
        factor = doc.width / (sum(widths) * mm)
        table = Table(data, colWidths=[w * mm * factor for w in widths], repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), brand),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f6f9f7')]),
            ('LINEBELOW', (0, 0), (-1, -1), 0.4, line),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))

        story.append(table)

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(muted)
        canvas.drawString(14 * mm, 9 * mm, "SmartMoney Hub")
        canvas.drawRightString(
            landscape(A4)[0] - 14 * mm, 9 * mm, "Page {}".format(document.page)
        )
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)

    return buffer.getvalue()


@app.route('/transactions/export')
@login_required
def export_transactions():
    """Download the (filtered) transaction history as a PDF."""

    if not REPORTLAB_AVAILABLE:
        flash("PDF export needs the reportlab package. Run: pip install reportlab", "error")
        return redirect(url_for('transactions'))

    f = parse_filters(request.args)
    year, month = parse_month(request.args.get('month'))
    info = month_info(year, month)

    items = fetch_transactions(session['user_id'], f, year, month)
    summary = summarize(items)

    # A history reads best by date; fall back to newest first
    sort = f.get('sort', 'newest')
    items = sort_transactions(items, sort)

    pdf = build_transactions_pdf(
        items,
        summary,
        session.get('user_name', ''),
        describe_period(f, info),
        describe_filters(f)
    )

    filename = "smartmoney-transactions-{}.pdf".format(date.today().isoformat())

    return Response(
        pdf,
        mimetype='application/pdf',
        headers={'Content-Disposition': 'attachment; filename="{}"'.format(filename)}
    )


# ---------------------------------------------------------------
# Budget
# ---------------------------------------------------------------
@app.route('/budget')
@login_required
def budget():

    user_id = session['user_id']
    year, month = parse_month(request.args.get('month'))
    info = month_info(year, month)
    start, next_start = month_range(year, month)

    status = budget_status(user_id, year, month)

    # What to do when the month is over budget
    cuts = None
    if not info['is_locked'] and status['deficit'] > 0:
        cuts = cut_suggestions(user_id, year, month, status['deficit'])

    # Where the money went
    rows = query_all(
        """
        SELECT category, SUM(amount) AS total
        FROM transactions
        WHERE user_id = %s AND type = 'Expense'
          AND transaction_date >= %s AND transaction_date < %s
        GROUP BY category
        ORDER BY total DESC
        """,
        (user_id, start, next_start)
    )

    categories = []
    for row in rows:
        total = float(row['total'])
        share = round(total / status['expense'] * 100, 1) if status['expense'] > 0 else 0.0
        categories.append({'name': row['category'], 'total': total, 'share': share})

    suggested_limit = status['spendable'] if status['income'] > 0 else None

    reserve = {
        'savings': round(status['income'] * SAVINGS_PERCENT / 100, 2),
        'emergency': round(status['income'] * EMERGENCY_PERCENT / 100, 2)
    }

    return render_template(
        'budget.html',
        active='budget',
        month=info,
        status=status,
        cuts=cuts,
        categories=categories,
        top_categories=categories[:3],
        suggested_limit=suggested_limit,
        reserve=reserve,
        savings_percent=SAVINGS_PERCENT,
        emergency_percent=EMERGENCY_PERCENT
    )


@app.route('/budget/limit', methods=['POST'])
@login_required
def set_budget_limit():

    user_id = session['user_id']
    year, month = parse_month(request.form.get('month'))
    info = month_info(year, month)

    back = redirect(url_for('budget', month=info['key']))

    if info['is_locked']:
        flash(LOCK_MESSAGE, "error")
        return back

    if request.form.get('action') == 'remove':
        execute(
            "DELETE FROM budgets WHERE user_id = %s AND month = %s",
            (user_id, info['key'])
        )
        flash("Spending limit removed.", "success")
        return back

    amount = parse_amount(request.form.get('limit_amount', '').strip())

    if amount is None:
        flash("Please enter a valid spending limit.", "error")
        return back

    existing = query_one(
        "SELECT id FROM budgets WHERE user_id = %s AND month = %s",
        (user_id, info['key'])
    )

    if existing:
        execute(
            "UPDATE budgets SET limit_amount = %s WHERE id = %s",
            (amount, existing['id'])
        )
    else:
        execute(
            "INSERT INTO budgets (user_id, month, limit_amount) VALUES (%s, %s, %s)",
            (user_id, info['key'], amount)
        )

    flash("Spending limit saved.", "success")
    return back


# ---------------------------------------------------------------
# Savings goals
# ---------------------------------------------------------------
@app.route('/savings')
@login_required
def savings():

    user_id = session['user_id']
    today = date.today()

    goals, surplus = load_goals(user_id)
    funds = current_funds(user_id)

    recent = [
        {
            'name': row['name'],
            'amount': float(row['amount']),
            'source': DEPOSIT_SOURCES.get(row['source'], 'savings fund'),
            'date': row['deposit_date'].isoformat()
        }
        for row in query_all(
            """
            SELECT d.amount, d.source, d.deposit_date, g.name
            FROM savings_deposits d
            JOIN savings_goals g ON g.id = d.goal_id
            WHERE d.user_id = %s
            ORDER BY d.deposit_date DESC, d.id DESC
            LIMIT 6
            """,
            (user_id,)
        )
    ]

    emergency_uses = [
        {
            'reason': row['reason'],
            'amount': float(row['amount']),
            'date': row['withdraw_date'].isoformat()
        }
        for row in query_all(
            """
            SELECT amount, reason, withdraw_date
            FROM emergency_withdrawals
            WHERE user_id = %s
            ORDER BY withdraw_date DESC, id DESC
            LIMIT 5
            """,
            (user_id,)
        )
    ]

    # How each month's income was split (newest first)
    split = []

    for back in range(6):
        year, month = shift_month(today.year, today.month, -back)
        income, _ = month_totals(user_id, year, month)

        savings_part = round(income * SAVINGS_PERCENT / 100, 2)
        emergency_part = round(income * EMERGENCY_PERCENT / 100, 2)

        split.append({
            'label': date(year, month, 1).strftime('%B %Y'),
            'income': income,
            'savings': savings_part,
            'emergency': emergency_part,
            'spendable': round(income - savings_part - emergency_part, 2)
        })

    return render_template(
        'savings.html',
        active='savings',
        goals=goals,
        surplus=surplus,
        recent=recent,
        emergency_uses=emergency_uses,
        split=split,
        funds=funds,
        savings_percent=SAVINGS_PERCENT,
        emergency_percent=EMERGENCY_PERCENT,
        spendable_percent=100 - SAVINGS_PERCENT - EMERGENCY_PERCENT,
        saved_total=sum(g['saved'] for g in goals),
        saved_month=saved_in_month(user_id, today.year, today.month),
        open_goals=sum(1 for g in goals if not g['reached']),
        today=today.isoformat()
    )


@app.route('/savings/goals', methods=['POST'])
@login_required
def add_goal():

    name = request.form.get('name', '').strip()
    amount = parse_amount(request.form.get('target_amount', '').strip())
    target_date = request.form.get('target_date', '').strip()

    if not name or len(name) > 100:
        flash("Please enter a goal name (maximum 100 characters).", "error")
        return redirect(url_for('savings'))

    if amount is None:
        flash("Please enter a valid target amount.", "error")
        return redirect(url_for('savings'))

    if target_date:
        try:
            parsed = datetime.strptime(target_date, '%Y-%m-%d').date()
        except ValueError:
            flash("Invalid target date.", "error")
            return redirect(url_for('savings'))

        if parsed < date.today():
            flash("Target date cannot be in the past.", "error")
            return redirect(url_for('savings'))
    else:
        target_date = None

    execute(
        """
        INSERT INTO savings_goals (user_id, name, target_amount, target_date)
        VALUES (%s, %s, %s, %s)
        """,
        (session['user_id'], name, amount, target_date)
    )

    flash("Savings goal created.", "success")
    return redirect(url_for('savings'))


@app.route('/savings/goals/<int:goal_id>/deposit', methods=['POST'])
@login_required
def deposit_to_goal(goal_id):

    user_id = session['user_id']

    goal = query_one(
        """
        SELECT g.*,
               (SELECT COALESCE(SUM(d.amount), 0)
                FROM savings_deposits d WHERE d.goal_id = g.id) AS saved
        FROM savings_goals g
        WHERE g.id = %s AND g.user_id = %s
        """,
        (goal_id, user_id)
    )

    if goal is None:
        flash("Savings goal not found.", "error")
        return redirect(url_for('savings'))

    amount = parse_amount(request.form.get('amount', '').strip())

    if amount is None:
        flash("Please enter a valid amount.", "error")
        return redirect(url_for('savings'))

    remaining = float(goal['target_amount']) - float(goal['saved'])

    if remaining <= 0.005:
        flash("This goal is already reached.", "error")
        return redirect(url_for('savings'))

    if amount > remaining + 0.005:
        flash(f"Only ৳ {remaining:,.2f} is needed to reach this goal.", "error")
        return redirect(url_for('savings'))

    # Where does the money come from? The savings fund, the emergency fund
    # or the spendable balance.
    source = request.form.get('source', 'savings')

    if source not in DEPOSIT_SOURCES:
        source = 'savings'

    funds = current_funds(user_id)

    available = {
        'savings': funds['savings_free'],
        'emergency': funds['emergency_balance'],
        'balance': funds['balance']
    }[source]

    if amount > available + 0.005:
        if source == 'savings':
            flash(
                f"Only ৳ {max(available, 0):,.2f} is free in your savings fund. "
                f"{SAVINGS_PERCENT}% of every income is added to it automatically. "
                "You can also choose another place to take the money from.",
                "error"
            )
        else:
            flash(
                f"Only ৳ {max(available, 0):,.2f} is available in your {DEPOSIT_SOURCES[source]}.",
                "error"
            )
        return redirect(url_for('savings'))

    execute(
        """
        INSERT INTO savings_deposits (goal_id, user_id, amount, source, deposit_date)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (goal_id, user_id, amount, source, date.today())
    )

    if amount >= remaining - 0.005:
        flash(f"Goal reached: {goal['name']}!", "success")
    else:
        flash(f"৳ {amount:,.2f} moved to {goal['name']} from your {DEPOSIT_SOURCES[source]}.", "success")

    return redirect(url_for('savings'))


@app.route('/savings/goals/<int:goal_id>/delete', methods=['POST'])
@login_required
def delete_goal(goal_id):

    user_id = session['user_id']

    goal = query_one(
        """
        SELECT g.id,
               (SELECT COALESCE(SUM(d.amount), 0)
                FROM savings_deposits d WHERE d.goal_id = g.id) AS saved
        FROM savings_goals g
        WHERE g.id = %s AND g.user_id = %s
        """,
        (goal_id, user_id)
    )

    if goal is None:
        flash("Savings goal not found.", "error")
        return redirect(url_for('savings'))

    # Remember where the money came from before it is deleted
    parts = {
        row['source']: float(row['total'])
        for row in query_all(
            """
            SELECT source, COALESCE(SUM(amount), 0) AS total
            FROM savings_deposits
            WHERE goal_id = %s AND user_id = %s
            GROUP BY source
            """,
            (goal_id, user_id)
        )
    }

    execute(
        "DELETE FROM savings_goals WHERE id = %s AND user_id = %s",
        (goal_id, user_id)
    )

    returned = [
        f"৳ {parts[key]:,.2f} to your {label}"
        for key, label in DEPOSIT_SOURCES.items()
        if parts.get(key, 0) > 0
    ]

    if returned:
        flash("Goal deleted. " + ", ".join(returned) + " went back.", "success")
    else:
        flash("Goal deleted.", "success")

    return redirect(url_for('savings'))


@app.route('/savings/emergency/use', methods=['POST'])
@login_required
def use_emergency():
    """Take money out of the emergency fund. It is added to your balance."""

    user_id = session['user_id']

    amount = parse_amount(request.form.get('amount', '').strip())
    reason = request.form.get('reason', '').strip()

    if amount is None:
        flash("Please enter a valid amount.", "error")
        return redirect(url_for('savings'))

    if not reason or len(reason) > 150:
        flash("Please write what the emergency is for (maximum 150 characters).", "error")
        return redirect(url_for('savings'))

    balance = current_funds(user_id)['emergency_balance']

    if amount > balance + 0.005:
        flash(f"Only ৳ {max(balance, 0):,.2f} is in your emergency fund.", "error")
        return redirect(url_for('savings'))

    execute(
        """
        INSERT INTO emergency_withdrawals (user_id, amount, reason, withdraw_date)
        VALUES (%s, %s, %s, %s)
        """,
        (user_id, amount, reason, date.today())
    )

    flash(
        f"৳ {amount:,.2f} moved from your emergency fund to your balance ({reason}).",
        "success"
    )
    return redirect(url_for('savings'))


# ---------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------
@app.route('/analysis')
@login_required
def analysis():

    user_id = session['user_id']
    today = date.today()

    range_months = 12 if request.args.get('range') == '12' else 6

    months = [
        shift_month(today.year, today.month, -back)
        for back in range(range_months - 1, -1, -1)
    ]

    first_day = date(months[0][0], months[0][1], 1)
    _, end_day = month_range(today.year, today.month)

    # Income and expense per month
    rows = query_all(
        """
        SELECT YEAR(transaction_date) AS y, MONTH(transaction_date) AS m,
               type, SUM(amount) AS total
        FROM transactions
        WHERE user_id = %s AND transaction_date >= %s AND transaction_date < %s
        GROUP BY y, m, type
        """,
        (user_id, first_day, end_day)
    )

    by_month = {(r['y'], r['m'], r['type']): float(r['total']) for r in rows}

    # Money moved to savings per month
    rows = query_all(
        """
        SELECT YEAR(deposit_date) AS y, MONTH(deposit_date) AS m,
               SUM(amount) AS total
        FROM savings_deposits
        WHERE user_id = %s AND deposit_date >= %s AND deposit_date < %s
        GROUP BY y, m
        """,
        (user_id, first_day, end_day)
    )

    saved_by_month = {(r['y'], r['m']): float(r['total']) for r in rows}

    # Expense by category for the whole period
    rows = query_all(
        """
        SELECT category, SUM(amount) AS total
        FROM transactions
        WHERE user_id = %s AND type = 'Expense'
          AND transaction_date >= %s AND transaction_date < %s
        GROUP BY category
        ORDER BY total DESC
        """,
        (user_id, first_day, end_day)
    )

    category_labels = [r['category'] for r in rows]
    category_values = [float(r['total']) for r in rows]

    labels = [date(y, m, 1).strftime('%b %Y') for y, m in months]
    income = [by_month.get((y, m, 'Income'), 0.0) for y, m in months]
    expense = [by_month.get((y, m, 'Expense'), 0.0) for y, m in months]
    net = [round(i - e, 2) for i, e in zip(income, expense)]
    saved = [saved_by_month.get((y, m), 0.0) for y, m in months]

    rate = [
        round((income[i] - expense[i]) / income[i] * 100, 1) if income[i] > 0 else None
        for i in range(len(months))
    ]

    running = saved_until(user_id, first_day)
    cumulative = []
    for value in saved:
        running += value
        cumulative.append(round(running, 2))

    # ---- Summary numbers (only months that had activity) ----
    active_months = [i for i in range(len(months)) if income[i] > 0 or expense[i] > 0]
    count = len(active_months)

    summary = {
        'avg_income': sum(income[i] for i in active_months) / count if count else 0.0,
        'avg_expense': sum(expense[i] for i in active_months) / count if count else 0.0,
        'avg_net': sum(net[i] for i in active_months) / count if count else 0.0,
        'total_saved': cumulative[-1] if cumulative else 0.0
    }

    # ---- Plain-language insights ----
    insights = []

    if not active_months:
        insights.append("Add some transactions to see insights here.")
    else:
        over = [labels[i] for i in active_months if expense[i] > income[i]]

        if over:
            insights.append(
                f"You spent more than you earned in {len(over)} of {count} "
                f"active months ({', '.join(over)})."
            )
        else:
            insights.append(f"You stayed within your income in all {count} active months.")

        total_expense = sum(category_values)
        if category_labels and total_expense > 0:
            share = category_values[0] / total_expense * 100
            insights.append(
                f"{category_labels[0]} is your biggest expense, "
                f"{share:.0f}% of your spending."
            )

        if len(expense) > 1 and expense[-2] > 0:
            change = (expense[-1] - expense[-2]) / expense[-2] * 100
            if round(change) != 0:
                direction = "higher" if change > 0 else "lower"
                insights.append(
                    f"This month's expense is {abs(change):.0f}% {direction} "
                    "than last month."
                )

        valid_rates = [r for r in rate if r is not None]
        if valid_rates:
            avg_rate = sum(valid_rates) / len(valid_rates)
            insights.append(f"Your average savings rate is {avg_rate:.0f}% of income.")

        best = max(active_months, key=lambda i: net[i])
        if net[best] > 0:
            insights.append(
                f"Your best month was {labels[best]}, when you kept "
                f"৳ {net[best]:,.2f} after expenses."
            )

        if summary['total_saved'] > 0:
            insights.append(
                f"You have moved ৳ {summary['total_saved']:,.2f} into savings goals so far."
            )

    chart_data = {
        'labels': labels,
        'income': income,
        'expense': expense,
        'net': net,
        'saved': saved,
        'cumulative': cumulative,
        'rate': rate,
        'categories': {'labels': category_labels, 'values': category_values}
    }

    return render_template(
        'analysis.html',
        active='analysis',
        range_months=range_months,
        summary=summary,
        insights=insights,
        chart_data=chart_data
    )


# ---------------------------------------------------------------
# Recurring transactions
# ---------------------------------------------------------------
@app.route('/recurring')
@login_required
def recurring():

    user_id = session['user_id']
    today = date.today()
    month_key = f"{today.year:04d}-{today.month:02d}"
    start, next_start = month_range(today.year, today.month)

    rows = query_all(
        """
        SELECT r.*,
               (SELECT COUNT(*) FROM recurring_runs x
                WHERE x.recurring_id = r.id AND x.month = %s) AS done,
               (SELECT COUNT(*) FROM transactions t
                WHERE t.recurring_id = r.id
                  AND t.transaction_date >= %s AND t.transaction_date < %s) AS added
        FROM recurring_transactions r
        WHERE r.user_id = %s
        ORDER BY r.active DESC, r.day_of_month, r.id
        """,
        (month_key, start, next_start, user_id)
    )

    items = []

    for row in rows:
        day = int(row['day_of_month'])
        is_expense = row['type'] == 'Expense'
        active = bool(row['active'])
        done = bool(row['done'])
        added = int(row['added']) > 0

        # What is happening with this item this month?
        if not active:
            state = 'paused'
        elif added:
            state = 'added'
        elif done and day < today.day:
            state = 'skipped'      # the day had already passed when it was saved
        elif done:
            state = 'removed'      # this month's copy was deleted
        else:
            state = 'waiting'      # income that is waiting for its day

        next_date = next_recurring_date(day, done)

        items.append({
            'id': row['id'],
            'type': row['type'],
            'title': row['title'],
            'amount': float(row['amount']),
            'category': row['category'],
            'priority': row['priority'],
            'day': day,
            'description': row['description'] or '',
            'active': active,
            'state': state,
            'next_date': next_date.isoformat() if active else ''
        })

    monthly_out = sum(i['amount'] for i in items if i['active'] and i['type'] == 'Expense')
    monthly_in = sum(i['amount'] for i in items if i['active'] and i['type'] == 'Income')

    return render_template(
        'recurring.html',
        active='recurring',
        items=items,
        categories=CATEGORIES,
        income_categories=INCOME_CATEGORIES,
        expense_categories=EXPENSE_CATEGORIES,
        monthly_out=monthly_out,
        monthly_in=monthly_in,
        month_label=today.strftime('%B %Y')
    )


@app.route('/recurring/add', methods=['POST'])
@login_required
def add_recurring():

    user_id = session['user_id']
    form = request.form

    category = form.get('category', '').strip()
    transaction_type = CATEGORY_TYPE.get(category, '')
    title = form.get('title', '').strip()
    amount = parse_amount(form.get('amount', '').strip())
    priority = form.get('priority', '').strip()
    description = form.get('description', '').strip()

    try:
        day = int(form.get('day_of_month', ''))
    except ValueError:
        day = 0

    if transaction_type not in ('Income', 'Expense'):
        flash("Please choose a category.", "error")
    elif not title or len(title) > 150:
        flash("Please enter a title (maximum 150 characters).", "error")
    elif amount is None:
        flash("Please enter a valid amount.", "error")
    elif category not in CATEGORIES:
        flash("Please choose a category.", "error")
    elif not 1 <= day <= 31:
        flash("Day of the month must be between 1 and 31.", "error")
    elif transaction_type == 'Expense' and priority not in ('High', 'Medium', 'Low'):
        flash("Please choose a priority for the expense.", "error")
    else:
        if transaction_type == 'Income':
            priority = '-'

        new_id = execute(
            """
            INSERT INTO recurring_transactions
                (user_id, type, title, amount, category, priority,
                 day_of_month, description)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (user_id, transaction_type, title, amount, category,
             priority, day, description)
        )

        # If this month's day has already passed, start from next month
        skip_recurring_this_month(new_id, day)
        ensure_recurring(user_id)

        added_now = query_one(
            "SELECT COUNT(*) AS n FROM transactions WHERE recurring_id = %s AND user_id = %s",
            (new_id, user_id)
        )['n']

        if added_now:
            flash(
                "Saved. It was added to this month's transactions and will repeat every month.",
                "success"
            )
        else:
            today = date.today()
            run_exists = query_one(
                "SELECT recurring_id FROM recurring_runs WHERE recurring_id = %s AND month = %s",
                (new_id, f"{today.year:04d}-{today.month:02d}")
            )
            first = next_recurring_date(day, bool(run_exists))

            if first.year == today.year and first.month == today.month:
                flash("Saved. It will be added on {}.".format(first.strftime('%d %b %Y')), "success")
            else:
                flash(
                    "Saved. Day {} has already passed this month, so it will first be added on {}.".format(
                        day, first.strftime('%d %b %Y')
                    ),
                    "success"
                )

    return redirect(url_for('recurring'))


@app.route('/recurring/<int:recurring_id>/toggle', methods=['POST'])
@login_required
def toggle_recurring(recurring_id):

    user_id = session['user_id']

    row = query_one(
        "SELECT id, active, day_of_month FROM recurring_transactions WHERE id = %s AND user_id = %s",
        (recurring_id, user_id)
    )

    if row is None:
        flash("Recurring item not found.", "error")
        return redirect(url_for('recurring'))

    if row['active']:
        execute(
            "UPDATE recurring_transactions SET active = 0 WHERE id = %s AND user_id = %s",
            (recurring_id, user_id)
        )
        flash("Paused. Nothing will be added until you resume it.", "success")
    else:
        execute(
            "UPDATE recurring_transactions SET active = 1 WHERE id = %s AND user_id = %s",
            (recurring_id, user_id)
        )
        skip_recurring_this_month(recurring_id, row['day_of_month'])
        flash("Resumed.", "success")

    return redirect(url_for('recurring'))


@app.route('/recurring/<int:recurring_id>/delete', methods=['POST'])
@login_required
def delete_recurring(recurring_id):

    user_id = session['user_id']

    row = query_one(
        "SELECT id FROM recurring_transactions WHERE id = %s AND user_id = %s",
        (recurring_id, user_id)
    )

    if row is None:
        flash("Recurring item not found.", "error")
        return redirect(url_for('recurring'))

    # Keep the transactions that were already added
    execute(
        "UPDATE transactions SET recurring_id = NULL WHERE recurring_id = %s AND user_id = %s",
        (recurring_id, user_id)
    )

    execute(
        "DELETE FROM recurring_transactions WHERE id = %s AND user_id = %s",
        (recurring_id, user_id)
    )

    flash("Recurring item deleted. Past transactions were kept.", "success")
    return redirect(url_for('recurring'))


def start_database():
    """Create the tables when the app starts. If MySQL cannot be reached,
    print a short, clear message instead of a long error."""

    try:
        init_db()

    except pymysql.err.OperationalError as error:

        code = error.args[0] if error.args else None
        line = "=" * 64

        print("\n" + line)
        print("Could not connect to the MySQL database.")
        print(line)

        if code == 2003:
            print(f"MySQL is not running on {DB_HOST}:{DB_PORT}.")
            print("Start it, then run this app again:")
            print("    sudo systemctl start mysql")
            print("    (or: sudo systemctl start mariadb)")
            print("Check that it is running:")
            print("    sudo systemctl status mysql")

        elif code == 1045:
            print(f"Wrong user or password for '{DB_USER}'.")
            print("Check DB_USER and DB_PASSWORD at the top of app.py.")

        elif code in (1044, 1142, 1227):
            print(f"The user '{DB_USER}' does not have enough permission on '{DB_NAME}'.")
            print("In MySQL run:")
            print(f"    GRANT ALL PRIVILEGES ON {DB_NAME}.* TO '{DB_USER}'@'localhost';")
            print("    FLUSH PRIVILEGES;")

        else:
            print(f"MySQL said: {error}")

        print(line + "\n")
        sys.exit(1)


start_database()


# Run Flask Application
if __name__ == '__main__':
    app.run(debug=True)
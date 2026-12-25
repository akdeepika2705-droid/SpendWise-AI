import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import (
    Flask, flash, jsonify, redirect, render_template, request, session, url_for
)
from werkzeug.security import check_password_hash, generate_password_hash

from document_analyzer import allowed_document, analyze_document
from prism_evaluator import compute_financial_context, evaluate_purchase_with_prism

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "spendwise-dev-secret-change-in-prod")
app.permanent_session_lifetime = timedelta(days=30)

# --- SQLite Configuration ---
DB_PATH = Path(__file__).resolve().parent / "spendwise_ai.db"


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                monthly_income REAL DEFAULT NULL,
                monthly_savings_goal REAL DEFAULT 5000.0,
                preferred_language TEXT NOT NULL DEFAULT 'English',
                reset_token TEXT DEFAULT NULL,
                reset_token_expiry TEXT DEFAULT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                tx_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                tx_type TEXT NOT NULL CHECK(tx_type IN ('income', 'expense', 'essential')),
                amount REAL NOT NULL,
                tx_date TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS purchase_evaluations (
                eval_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                price REAL NOT NULL,
                wait_prob REAL NOT NULL,
                buy_now_prob REAL NOT NULL,
                avoid_prob REAL NOT NULL,
                recommendation TEXT NOT NULL,
                reasoning TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'fallback',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS document_analyses (
                doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                total_spend REAL NOT NULL,
                leakage_total REAL NOT NULL,
                category_json TEXT NOT NULL,
                recurring_json TEXT NOT NULL,
                highlights_json TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'local_document_parser',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
            """
        )
        conn.commit()


# --- Helpers ---
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ALLOWED_LANGUAGES = {"English", "Tamil", "Hindi", "Telugu", "Kannada", "Malayalam"}


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to access SpendWise AI.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


# --- Routes ---
@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        monthly_income_raw = request.form.get("monthly_income", "").strip()
        savings_goal_raw = request.form.get("monthly_savings_goal", "").strip()
        preferred_language = request.form.get("preferred_language", "English").strip()

        errors = []
        if len(full_name) < 2:
            errors.append("Full name must be at least 2 characters.")
        if not EMAIL_REGEX.match(email):
            errors.append("Please enter a valid email address.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters long.")
        if password != confirm_password:
            errors.append("Passwords do not match.")
        if preferred_language not in ALLOWED_LANGUAGES:
            errors.append("Please select a valid preferred language.")

        monthly_income = None
        if monthly_income_raw:
            try:
                monthly_income = float(monthly_income_raw)
                if monthly_income < 0:
                    errors.append("Monthly income cannot be negative.")
            except ValueError:
                errors.append("Monthly income must be a valid number.")

        monthly_savings_goal = 5000.0
        if savings_goal_raw:
            try:
                monthly_savings_goal = float(savings_goal_raw)
                if monthly_savings_goal < 0:
                    errors.append("Monthly savings goal cannot be negative.")
            except ValueError:
                errors.append("Monthly savings goal must be a valid number.")

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template("register.html", form_data=request.form)

        password_hash = generate_password_hash(password, method="pbkdf2:sha256")

        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO users
                        (full_name, email, password_hash, monthly_income, monthly_savings_goal, preferred_language)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        full_name,
                        email,
                        password_hash,
                        monthly_income,
                        monthly_savings_goal,
                        preferred_language,
                    ),
                )
                conn.commit()

            flash("Account created successfully! Please log in.", "success")
            return redirect(url_for("login"))

        except sqlite3.IntegrityError:
            flash("An account with this email already exists.", "danger")
            return render_template("register.html", form_data=request.form)
        except sqlite3.Error as err:
            flash(f"Database error: {err}", "danger")
            return render_template("register.html", form_data=request.form)

    return render_template("register.html", form_data={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        remember_me = request.form.get("remember_me") == "on"

        if not EMAIL_REGEX.match(email) or not password:
            flash("Please enter a valid email and password.", "danger")
            return render_template("login.html", email=email)

        try:
            with get_db_connection() as conn:
                user = conn.execute(
                    """
                    SELECT user_id, full_name, email, password_hash,
                           monthly_income, monthly_savings_goal, preferred_language
                    FROM users
                    WHERE email = ?
                    """,
                    (email,),
                ).fetchone()

            if user and check_password_hash(user["password_hash"], password):
                session.clear()
                session.permanent = remember_me
                session["user_id"] = user["user_id"]
                session["full_name"] = user["full_name"]
                session["email"] = user["email"]
                session["preferred_language"] = user["preferred_language"]
                session["monthly_savings_goal"] = float(
                    user["monthly_savings_goal"] if user["monthly_savings_goal"] is not None else 5000.0
                )

                flash(f"Welcome back, {user['full_name']}!", "success")
                return redirect(url_for("dashboard"))

            flash("Invalid email or password.", "danger")
            return render_template("login.html", email=email)

        except sqlite3.Error as err:
            flash(f"Database error: {err}", "danger")
            return render_template("login.html", email=email)

    return render_template("login.html", email="")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return render_template("forgot_password.html")

        try:
            with get_db_connection() as conn:
                user = conn.execute(
                    "SELECT user_id FROM users WHERE email = ?",
                    (email,),
                ).fetchone()

                if user:
                    token = secrets.token_urlsafe(32)
                    expiry = (datetime.utcnow() + timedelta(minutes=30)).isoformat()
                    conn.execute(
                        "UPDATE users SET reset_token = ?, reset_token_expiry = ? WHERE user_id = ?",
                        (token, expiry, user["user_id"]),
                    )
                    conn.commit()

            flash(
                "If an account exists for that email, a password reset link has been sent.",
                "info",
            )
            return redirect(url_for("login"))
        except sqlite3.Error as err:
            flash(f"Database error: {err}", "danger")

    return render_template("forgot_password.html")


@app.route("/dashboard")
@login_required
def dashboard():
    with get_db_connection() as conn:
        ctx = compute_financial_context(conn, session["user_id"])
        history = conn.execute(
            """
            SELECT item_name, price, wait_prob, buy_now_prob, avoid_prob, recommendation, source, created_at
            FROM purchase_evaluations
            WHERE user_id = ?
            ORDER BY eval_id DESC
            LIMIT 5
            """,
            (session["user_id"],),
        ).fetchall()
        recent_docs = conn.execute(
            """
            SELECT doc_id, filename, total_spend, leakage_total, source, created_at
            FROM document_analyses
            WHERE user_id = ?
            ORDER BY doc_id DESC
            LIMIT 5
            """,
            (session["user_id"],),
        ).fetchall()

    return render_template(
        "dashboard.html",
        full_name=session.get("full_name"),
        savings_goal=ctx["savings_goal"],
        language=ctx["preferred_language"],
        ctx=ctx,
        history=[dict(r) for r in history],
        recent_documents=[dict(r) for r in recent_docs],
    )


@app.route("/transactions/quick-add", methods=["POST"])
@login_required
def quick_add_transaction():
    title = request.form.get("title", "").strip()
    category = request.form.get("category", "General").strip()
    tx_type = request.form.get("tx_type", "expense").strip()
    amount_raw = request.form.get("amount", "").strip()

    if tx_type not in {"income", "expense", "essential"}:
        flash("Invalid transaction type.", "danger")
        return redirect(url_for("dashboard"))

    try:
        amount = float(amount_raw)
        if not title or amount <= 0:
            raise ValueError()
    except ValueError:
        flash("Enter a valid description and positive amount.", "danger")
        return redirect(url_for("dashboard"))

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO transactions (user_id, title, category, tx_type, amount)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session["user_id"], title, category, tx_type, amount),
        )
        conn.commit()

    flash("Financial entry saved.", "success")
    return redirect(url_for("dashboard"))


@app.route("/api/before-you-buy", methods=["POST"])
@login_required
def before_you_buy():
    payload = request.get_json(silent=True) or request.form
    item_name = str(payload.get("item_name", "")).strip()
    price_raw = payload.get("price", "")

    try:
        price = float(price_raw)
        if not item_name or price <= 0:
            return jsonify({"error": "Please enter a valid item name and price."}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "Price must be a valid number."}), 400

    with get_db_connection() as conn:
        ctx = compute_financial_context(conn, session["user_id"])
        result = evaluate_purchase_with_prism(item_name, price, ctx)

        probs = result["probabilities"]
        conn.execute(
            """
            INSERT INTO purchase_evaluations
                (user_id, item_name, price, wait_prob, buy_now_prob, avoid_prob, recommendation, reasoning, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                item_name,
                price,
                probs["wait"],
                probs["buy_now"],
                probs["avoid"],
                result["recommendation"],
                result["reasoning"],
                result["source"],
            ),
        )
        conn.commit()

        history = conn.execute(
            """
            SELECT item_name, price, wait_prob, buy_now_prob, avoid_prob, recommendation, source, created_at
            FROM purchase_evaluations
            WHERE user_id = ?
            ORDER BY eval_id DESC
            LIMIT 5
            """,
            (session["user_id"],),
        ).fetchall()

    return jsonify(
        {
            "item_name": item_name,
            "price": price,
            "context": ctx,
            "evaluation": result,
            "history": [dict(r) for r in history],
        }
    )


@app.route("/api/documents/analyze", methods=["POST"])
@login_required
def analyze_document_route():
    file = request.files.get("document")
    import_to_tx = request.form.get("import_transactions", "true").lower() == "true"

    if not file or not file.filename:
        return jsonify({"error": "Please select a receipt, bill, CSV, or TXT file."}), 400

    if not allowed_document(file.filename):
        return jsonify({"error": "Unsupported file type. Use PNG, JPG, WEBP, PDF, CSV, or TXT."}), 400

    raw_bytes = file.read()
    if not raw_bytes:
        return jsonify({"error": "Uploaded file is empty."}), 400

    report = analyze_document(file.filename, file.mimetype or "", raw_bytes)

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO document_analyses
                (user_id, filename, total_spend, leakage_total, category_json, recurring_json, highlights_json, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                report["filename"],
                report["total_spend"],
                report["leakage_total"],
                json.dumps(report["category_breakdown"]),
                json.dumps(report["recurring_items"]),
                json.dumps(report["highlights"]),
                report["source"],
            ),
        )

        if import_to_tx:
            for item in report["items"]:
                if item["amount"] > 0:
                    tx_type = (
                        "essential"
                        if item["category"] in {"Utilities & Bills", "Groceries"}
                        else "expense"
                    )
                    conn.execute(
                        """
                        INSERT INTO transactions (user_id, title, category, tx_type, amount)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            session["user_id"],
                            item["title"],
                            item["category"],
                            tx_type,
                            item["amount"],
                        ),
                    )

        conn.commit()
        ctx = compute_financial_context(conn, session["user_id"])

        recent_docs = conn.execute(
            """
            SELECT doc_id, filename, total_spend, leakage_total, source, created_at
            FROM document_analyses
            WHERE user_id = ?
            ORDER BY doc_id DESC
            LIMIT 5
            """,
            (session["user_id"],),
        ).fetchall()

    return jsonify(
        {
            "report": report,
            "context": ctx,
            "recent_documents": [dict(r) for r in recent_docs],
        }
    )


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


if __name__ == "__main__":
    init_db()
    app.run(debug=True)
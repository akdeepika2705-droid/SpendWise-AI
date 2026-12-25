import json
import os
import re
import requests


def compute_financial_context(conn, user_id: int) -> dict:
    user = conn.execute(
        """
        SELECT monthly_income, monthly_savings_goal, preferred_language
        FROM users WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()

    monthly_income = float(user["monthly_income"] or 0.0) if user else 0.0
    savings_goal = float(user["monthly_savings_goal"] or 5000.0) if user else 5000.0
    language = (user["preferred_language"] or "English") if user else "English"

    rows = conn.execute(
        """
        SELECT tx_type, COALESCE(SUM(amount), 0) AS total
        FROM transactions
        WHERE user_id = ?
          AND strftime('%Y-%m', tx_date) = strftime('%Y-%m', 'now')
        GROUP BY tx_type
        """,
        (user_id,),
    ).fetchall()

    totals = {r["tx_type"]: float(r["total"]) for r in rows}
    logged_income = totals.get("income", 0.0)
    effective_income = logged_income if logged_income > 0 else monthly_income
    essential_expenses = totals.get("essential", 0.0)
    discretionary_spent = totals.get("expense", 0.0)

    available_budget = max(
        0.0, effective_income - essential_expenses - savings_goal - discretionary_spent
    )

    return {
        "monthly_income": round(effective_income, 2),
        "essential_expenses": round(essential_expenses, 2),
        "discretionary_spent": round(discretionary_spent, 2),
        "savings_goal": round(savings_goal, 2),
        "available_budget": round(available_budget, 2),
        "preferred_language": language,
    }


def _normalize_probs(wait_p: float, buy_p: float, avoid_p: float) -> dict:
    wait_p = max(0.0, float(wait_p))
    buy_p = max(0.0, float(buy_p))
    avoid_p = max(0.0, float(avoid_p))
    total = wait_p + buy_p + avoid_p
    if total <= 0:
        return {"wait": 70.0, "buy_now": 15.0, "avoid": 15.0}

    w = round((wait_p / total) * 100, 1)
    b = round((buy_p / total) * 100, 1)
    a = round(100.0 - w - b, 1)
    return {"wait": w, "buy_now": b, "avoid": max(0.0, a)}


def _fallback_evaluation(item_name: str, price: float, ctx: dict) -> dict:
    avail = ctx["available_budget"]
    goal = ctx["savings_goal"]

    if avail <= 0 or price > avail * 1.25:
        probs = _normalize_probs(28, 7, 65)
        rec = "Avoid"
        reason = (
            f"₹{price:,.0f} exceeds your remaining buffer (₹{avail:,.0f}) after protecting "
            f"your ₹{goal:,.0f} monthly savings goal."
        )
    elif price > avail * 0.5:
        probs = _normalize_probs(76, 12, 12)
        rec = "Wait"
        reason = (
            f"₹{price:,.0f} uses over half of your remaining ₹{avail:,.0f} budget. "
            f"Waiting 7 days helps verify if {item_name} is necessary."
        )
    else:
        probs = _normalize_probs(25, 62, 13)
        rec = "Buy now"
        reason = (
            f"₹{price:,.0f} fits comfortably inside your ₹{avail:,.0f} remaining budget "
            f"without jeopardizing your ₹{goal:,.0f} savings goal."
        )

    return {
        "probabilities": probs,
        "recommendation": rec,
        "reasoning": reason,
        "source": "local_context_fallback",
    }


def evaluate_purchase_with_prism(item_name: str, price: float, ctx: dict) -> dict:
    api_key = os.getenv("SARVAM_API_KEY", "").strip()
    url = os.getenv("SARVAM_PRISM_URL", "https://api.sarvam.ai/v1/chat/completions").strip()
    model = os.getenv("SARVAM_PRISM_MODEL", "sarvam-m").strip()

    if not api_key:
        return _fallback_evaluation(item_name, price, ctx)

    system_prompt = (
        "You are Sarvam Prism, a strict personal finance decision evaluator. "
        "Evaluate an intended purchase against the user's budget, essential expenses, "
        "and savings commitment. Respond ONLY with valid JSON in this exact schema: "
        '{"wait": number, "buy_now": number, "avoid": number, '
        '"recommendation": "Wait|Buy now|Avoid", "reasoning": "short 1-2 sentence explanation"}'
    )
    user_prompt = json.dumps(
        {
            "intended_purchase": item_name,
            "price_inr": price,
            "financial_context": ctx,
        }
    )

    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        content = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        match = re.search(r"\{.*\}", content, re.DOTALL)
        parsed = json.loads(match.group(0) if match else content)

        probs = _normalize_probs(
            parsed.get("wait", 70),
            parsed.get("buy_now", 15),
            parsed.get("avoid", 15),
        )
        rec = parsed.get("recommendation")
        if rec not in {"Wait", "Buy now", "Avoid"}:
            rec = max(
                [("Wait", probs["wait"]), ("Buy now", probs["buy_now"]), ("Avoid", probs["avoid"])],
                key=lambda x: x[1],
            )[0]

        return {
            "probabilities": probs,
            "recommendation": rec,
            "reasoning": str(parsed.get("reasoning", "")).strip()
            or "Evaluated against your monthly budget.",
            "source": "sarvam_prism",
        }
    except Exception:
        return _fallback_evaluation(item_name, price, ctx)
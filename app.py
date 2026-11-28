import os
import asyncio
import uuid

import requests
from flask import Flask, request, jsonify, send_from_directory

os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "ctoteam")
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "global")

PROJECT = os.environ["GOOGLE_CLOUD_PROJECT"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

app = Flask(__name__, static_folder=None)

SYSTEM = (
    "You are LoanCare, Mastech Digital's home-loan credit agent for DSAs "
    "and bank loan officers in India. ALWAYS use your tools to compute "
    "numbers — never calculate EMI, FOIR, LTV or eligibility yourself. "
    "Answer crisply in plain text (no markdown), using Indian lakh/crore "
    "formatting. Never promise sanction; the lending institution decides. "
    "If asked anything outside home-loan credit assessment, decline "
    "politely and return to the applicant's file."
)


# ----------------------- ADK tools (rules engine) -----------------------

def compute_emi(principal: float, annual_rate_percent: float,
                tenure_years: float) -> dict:
    """Compute the monthly EMI for a loan.

    Args:
        principal: Loan amount in rupees.
        annual_rate_percent: Annual interest rate in percent, e.g. 8.5.
        tenure_years: Loan tenure in years.

    Returns:
        dict with monthly_emi in rupees.
    """
    r = annual_rate_percent / 1200.0
    n = tenure_years * 12
    if r <= 0 or n <= 0:
        return {"monthly_emi": 0}
    emi = principal * r * (1 + r) ** n / ((1 + r) ** n - 1)
    return {"monthly_emi": round(emi)}


def rbi_ltv_cap(property_value: float) -> dict:
    """Return the RBI loan-to-value cap for a home-loan property.

    Args:
        property_value: Market value of the property in rupees.

    Returns:
        dict with ltv_percent and max_loan_by_ltv in rupees.
    """
    ltv = 0.90 if property_value <= 3000000 else (
        0.80 if property_value <= 7500000 else 0.75)
    return {"ltv_percent": ltv * 100,
            "max_loan_by_ltv": round(property_value * ltv)}


def home_loan_eligibility(monthly_income: float, existing_emis: float,
                          credit_score: int, age: int,
                          employment_type: str, property_value: float,
                          tenure_years: int,
                          annual_rate_percent: float) -> dict:
    """Full home-loan eligibility assessment per Indian lending norms.

    Args:
        monthly_income: Gross monthly income in rupees.
        existing_emis: Existing monthly EMI obligations in rupees.
        credit_score: Credit bureau score (300-900).
        age: Applicant age in years.
        employment_type: 'salaried' or 'self-employed'.
        property_value: Property market value in rupees.
        tenure_years: Requested tenure in years.
        annual_rate_percent: Interest rate percent per annum.

    Returns:
        dict with verdict, foir_percent, emi_capacity, max_loan_by_income,
        ltv_percent, max_loan_by_ltv, effective_tenure_years,
        max_eligible_loan, emi_at_max, score_band, rate_adjustment,
        dsa_payout_estimate.
    """
    foir = 0.40 if monthly_income < 25000 else (
        0.45 if monthly_income < 50000 else (
            0.50 if monthly_income < 100000 else 0.55))
    if employment_type != "salaried":
        foir -= 0.05
    if credit_score < 650:
        band, adj, ok = "below 650", "refer/decline", False
    elif credit_score < 700:
        band, adj, ok = "650-699", "+0.50%", True
    elif credit_score < 750:
        band, adj, ok = "700-749", "base rate", True
    else:
        band, adj, ok = "750+", "-0.25% (best)", True
    retire = 60 if employment_type == "salaried" else 65
    eff_ten = max(0, min(tenure_years, retire - age, 30))
    capacity = max(0.0, monthly_income * foir - existing_emis)
    r = annual_rate_percent / 1200.0
    n = eff_ten * 12
    by_income = (capacity * ((1 + r) ** n - 1) / (r * (1 + r) ** n)
                 if r > 0 and n > 0 else 0)
    ltv = rbi_ltv_cap(property_value)
    max_loan = min(by_income, ltv["max_loan_by_ltv"])
    emi_at_max = compute_emi(max_loan, annual_rate_percent,
                             eff_ten)["monthly_emi"] if eff_ten else 0
    if not ok:
        verdict = "NOT ELIGIBLE - credit score below cutoff"
    elif eff_ten < 5:
        verdict = "REFER - tenure too short at this age"
    elif max_loan < 500000:
        verdict = "REFER - eligible amount below minimum ticket"
    else:
        verdict = f"ELIGIBLE - up to Rs {round(max_loan):,}"
    return {"verdict": verdict, "foir_percent": foir * 100,
            "emi_capacity": round(capacity),
            "max_loan_by_income": round(by_income),
            "ltv_percent": ltv["ltv_percent"],
            "max_loan_by_ltv": ltv["max_loan_by_ltv"],
            "effective_tenure_years": eff_ten,
            "max_eligible_loan": round(max_loan),
            "emi_at_max": emi_at_max, "score_band": band,
            "rate_adjustment": adj,
            "dsa_payout_estimate": round(max_loan * 0.0035)}


def document_checklist(employment_type: str) -> dict:
    """Document checklist for a home-loan file.

    Args:
        employment_type: 'salaried' or 'self-employed'.

    Returns:
        dict with a list of required documents.
    """
    common = ["PAN, Aadhaar, photo", "Bank statements (6 months)",
              "Sale agreement, title deed chain, EC, approved plan",
              "Application form, CERSAI/CKYC consent"]
    emp = (["Salary slips (3 months)", "Form 16 / ITR (2 years)",
            "Employer ID"] if employment_type == "salaried" else
           ["ITR with computation (3 years)", "Audited financials",
            "GST returns (12 months)", "Business proof"])
    return {"documents": emp + common}


TABLE_APPS = f"{PROJECT}.loancare_demo.applications"
_bq_client = None


def bq():
    global _bq_client
    if _bq_client is None:
        from google.cloud import bigquery
        _bq_client = bigquery.Client(project=PROJECT)
    return _bq_client


def loan_graph_ontology() -> dict:
    """Describe the loan-portfolio knowledge graph stored in BigQuery.

    Ontology: Applicant, PAN, Employer, Property nodes; HAS_PAN, WORKS_AT,
    PLEDGES edges, materialised as BigQuery view loancare_demo.graph_edges
    over the applications table.

    Returns:
        dict with ontology description and live edge counts.
    """
    edges = {r.relation: r.n for r in bq().query(
        f"SELECT relation, COUNT(*) n FROM "
        f"`{PROJECT}.loancare_demo.graph_edges` GROUP BY 1").result()}
    return {"ontology": {
        "node_types": ["Applicant", "PAN", "Employer", "Property"],
        "edge_relations": {"HAS_PAN": "Applicant -> PAN",
                           "WORKS_AT": "Applicant -> Employer",
                           "PLEDGES": "Applicant -> Property"},
        "fraud_signals": ["one PAN used by multiple applicant identities",
                          "one property pledged on multiple applications"]},
        "live_counts": {"edges": edges},
        "storage": f"BigQuery view {PROJECT}.loancare_demo.graph_edges"}


def applicant_fraud_check() -> dict:
    """Detect duplicate/fraud signals in the loan book via the graph.

    Finds PANs shared by multiple applicant identities and properties
    pledged on multiple applications, from the BigQuery knowledge graph.

    Returns:
        dict with alerts, each naming the shared entity, relation,
        applicants involved and their applications.
    """
    q = f"""
    SELECT e.dst_node entity, e.relation,
           ARRAY_AGG(DISTINCT e.src_node) applicants
    FROM `{PROJECT}.loancare_demo.graph_edges` e
    WHERE e.relation IN ('HAS_PAN', 'PLEDGES')
    GROUP BY 1, 2
    HAVING COUNT(DISTINCT e.src_node) > 1
    """
    alerts = []
    for r in bq().query(q).result():
        ids = [i for i in r.applicants if i.replace("-", "").isalnum()]
        in_list = ", ".join(f"'{i}'" for i in ids)
        apps = [dict(name=a.name, app_id=a.app_id,
                     requested_amount=float(a.requested_amount))
                for a in bq().query(
                    f"SELECT name, app_id, requested_amount FROM "
                    f"`{TABLE_APPS}` WHERE applicant_id IN ({in_list})"
                ).result()]
        signal = ("one PAN used by multiple applicant identities"
                  if r.relation == "HAS_PAN" else
                  "one property pledged on multiple applications")
        alerts.append({"shared_entity": r.entity, "relation": r.relation,
                       "applicants": list(r.applicants),
                       "applications": apps, "signal": signal})
    return {"alerts_found": len(alerts), "alerts": alerts,
            "source": "knowledge graph over " + TABLE_APPS}


# ----------------------- ADK agent wiring -----------------------

AGENT_ERR = None
try:
    from google.adk.agents import Agent
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types as genai_types

    _agent = Agent(
        name="loancare",
        model=MODEL,
        description="Home-loan eligibility agent for DSAs and loan officers",
        instruction=SYSTEM,
        tools=[home_loan_eligibility, compute_emi, rbi_ltv_cap,
               document_checklist, loan_graph_ontology,
               applicant_fraud_check],
    )
    _sessions = InMemorySessionService()
    _runner = Runner(agent=_agent, app_name="loancare",
                     session_service=_sessions)
except Exception as e:  # keep container alive; REST fallback still works
    AGENT_ERR = str(e)
    _runner = None

if _runner:
    import threading

    def _warmup():
        try:
            asyncio.run(_ask("warmup", "Reply with OK only."))
        except Exception:
            pass

    threading.Thread(target=_warmup, daemon=True).start()


async def _ask(session_id: str, text: str) -> str:
    try:
        await _sessions.create_session(app_name="loancare", user_id="dsa",
                                       session_id=session_id)
    except Exception:
        pass
    msg = genai_types.Content(role="user",
                              parts=[genai_types.Part(text=text)])
    final = ""
    async for event in _runner.run_async(user_id="dsa",
                                         session_id=session_id,
                                         new_message=msg):
        if event.is_final_response() and event.content and event.content.parts:
            final = "".join(p.text or "" for p in event.content.parts)
    return final.strip()


def ask_agent(session_id: str, text: str) -> str:
    return asyncio.run(_ask(session_id, text))


def rest_fallback(prompt: str) -> str:
    import google.auth
    import google.auth.transport.requests
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    url = (f"https://aiplatform.googleapis.com/v1/projects/{PROJECT}"
           f"/locations/global/publishers/google/models/{MODEL}"
           ":generateContent")
    resp = requests.post(
        url, headers={"Authorization": f"Bearer {creds.token}"},
        json={"systemInstruction": {"parts": [{"text": SYSTEM}]},
              "contents": [{"role": "user", "parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.3,
                                   "maxOutputTokens": 500}},
        timeout=25)
    resp.raise_for_status()
    return resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


# ----------------------- HTTP endpoints -----------------------

@app.get("/")
@app.get("/app")
def home():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "index.html")
    with open(path, encoding="utf-8") as f:
        html = f.read()
    rev = os.environ.get("K_REVISION", "local")
    stamp = ("<div style='position:fixed;bottom:4px;right:8px;"
             "font-size:10px;color:#8aa0c0;z-index:99'>build " + rev +
             "</div></body>")
    html = html.replace("</body>", stamp)
    resp = app.response_class(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "agent": "adk" if _runner else "rest-only",
                    "agent_error": AGENT_ERR})


@app.get("/api/graph")
def graph():
    try:
        return jsonify(applicant_fraud_check())
    except Exception as e:
        return jsonify({"error": str(e)}), 503


@app.post("/api/explain")
def explain():
    d = request.get_json(force=True)
    prompt = (
        "Assess this applicant and explain the result for the DSA. Use the "
        "home_loan_eligibility tool with these inputs: monthly_income="
        f"{d.get('income')}, existing_emis={d.get('emis')}, credit_score="
        f"{d.get('score')}, age={d.get('age')}, employment_type="
        f"'{'salaried' if d.get('emp') == 'salaried' else 'self-employed'}',"
        f" property_value={d.get('pvalue')}, tenure_years={d.get('tenure')},"
        f" annual_rate_percent={d.get('rate')}. Then give a 3-paragraph "
        "assessment: capacity, binding constraint with sanctionable amount "
        "and EMI, and next steps for the DSA.")
    try:
        if _runner:
            return jsonify({"text": ask_agent(f"explain-{uuid.uuid4().hex}",
                                              prompt),
                            "source": "adk-agent"})
        raise RuntimeError(AGENT_ERR or "agent unavailable")
    except Exception:
        try:
            return jsonify({"text": rest_fallback(prompt), "source": "rest"})
        except Exception as e2:
            return jsonify({"error": str(e2)}), 503


@app.post("/api/chat")
def chat():
    d = request.get_json(force=True)
    session = d.get("session") or uuid.uuid4().hex
    text = (d.get("message") or "").strip()
    if not text:
        return jsonify({"error": "empty message"}), 400
    ctx = d.get("context")
    if ctx:
        text = f"Current applicant file: {ctx}\n\nDSA question: {text}"
    try:
        if _runner:
            return jsonify({"text": ask_agent(session, text),
                            "session": session, "source": "adk-agent"})
        raise RuntimeError(AGENT_ERR or "agent unavailable")
    except Exception:
        try:
            return jsonify({"text": rest_fallback(text), "session": session,
                            "source": "rest"})
        except Exception as e2:
            return jsonify({"error": str(e2)}), 503


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

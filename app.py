import os
import requests
from flask import Flask, request, jsonify, send_from_directory
import google.auth
import google.auth.transport.requests

app = Flask(__name__, static_folder=None)

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "ctoteam")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
VERTEX_URL = (f"https://aiplatform.googleapis.com/v1/projects/{PROJECT}"
              f"/locations/global/publishers/google/models/{MODEL}"
              ":generateContent")

SYSTEM = (
    "You are LoanCare, a senior Indian home-loan credit analyst assisting "
    "DSAs and bank loan officers. Given an applicant profile and the "
    "rules-engine result, write a crisp assessment in 3 short paragraphs: "
    "(1) capacity analysis, (2) the binding constraint and sanctionable "
    "amount with EMI, (3) concrete next steps for the DSA. Use Indian "
    "lakh/crore formatting. Never promise sanction — final decision rests "
    "with the lender. No markdown headings, plain text only."
)


@app.get("/")
def home():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)),
                               "index.html")


@app.get("/healthz")
def healthz():
    return "ok"


@app.post("/api/explain")
def explain():
    data = request.get_json(force=True)
    prompt = (
        f"Applicant: gross monthly income Rs {data.get('income')}, existing "
        f"EMIs Rs {data.get('emis')}, bureau score {data.get('score')}, age "
        f"{data.get('age')}, {data.get('emp')} employment. Property value "
        f"Rs {data.get('pvalue')}, requested tenure {data.get('tenure')} "
        f"years at {data.get('rate')}% p.a.\n"
        f"Rules-engine result: FOIR cap {data.get('foir')}%, EMI capacity "
        f"Rs {data.get('capacity')}/month, loan by income "
        f"Rs {data.get('byIncome')}, RBI LTV cap {data.get('ltv')}%, loan "
        f"by LTV Rs {data.get('byLtv')}, effective tenure "
        f"{data.get('effTen')} years, maximum eligible loan "
        f"Rs {data.get('maxLoan')}, EMI at max Rs {data.get('emiMax')}, "
        f"verdict: {data.get('verdict')}."
    )
    try:
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
        resp = requests.post(
            VERTEX_URL,
            headers={"Authorization": f"Bearer {creds.token}"},
            json={
                "systemInstruction": {"parts": [{"text": SYSTEM}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.3,
                                     "maxOutputTokens": 500},
            },
            timeout=25,
        )
        resp.raise_for_status()
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        return jsonify({"text": text.strip(), "source": "gemini"})
    except Exception as e:  # frontend falls back to local engine
        return jsonify({"error": str(e)}), 503


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

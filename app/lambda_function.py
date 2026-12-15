"""StudyMate - backend serverless (una sola funcion Lambda con Function URL).

Sirve la pagina (GET /) y la API (/api/*).
Servicios AWS: Lambda, Amazon Bedrock (Nova), Amazon Textract, Amazon Polly,
S3, DynamoDB, IAM y CloudWatch.
"""
import base64
import html as _html
import io
import json
import os
import re
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "us-east-2")
BUCKET = os.environ.get("BUCKET", "")
TABLE = os.environ.get("TABLE", "studymate")
MODEL = [os.environ.get("MODEL_ID", "amazon.nova-lite-v1:0")]
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "400"))
TZ = int(os.environ.get("TZ_OFFSET", "-3"))
PRICE_IN, PRICE_OUT = 0.06 / 1e6, 0.24 / 1e6  # USD por token (Nova Lite, estimado)
HERE = os.path.dirname(os.path.abspath(__file__))

s3 = boto3.client("s3", region_name=REGION)
bedrock = boto3.client("bedrock-runtime", region_name=REGION)
textract = boto3.client("textract", region_name=REGION)
polly = boto3.client("polly", region_name=REGION)
table = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)

USAGE = {"in": 0, "out": 0}
SYS = ("Sos StudyMate, un tutor de estudio amable y preciso. Respondés en español rioplatense, "
       "claro y sin relleno. Nunca inventás datos que no estén en el material del estudiante.")


class ApiError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- utilidades
def today():
    return (datetime.now(timezone.utc) + timedelta(hours=TZ)).date()


def clean(x):
    return json.loads(json.dumps(x), parse_float=Decimal)


def num(o):
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(type(o))


def out(status, body, ctype="application/json"):
    if not isinstance(body, str):
        body = json.dumps(body, default=num, ensure_ascii=False)
    return {"statusCode": status, "headers": {"Content-Type": ctype + "; charset=utf-8",
            "Cache-Control": "no-store"}, "body": body}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:50] or "x"


def db_get(uid, sk):
    return table.get_item(Key={"pk": f"U#{uid}", "sk": sk}).get("Item")


def db_put(uid, sk, data):
    table.put_item(Item=clean({"pk": f"U#{uid}", "sk": sk, **data}))


def db_docs(uid):
    q = table.query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("DOC#"))
    return q["Items"]


def check_limit():
    r = table.update_item(Key={"pk": f"LIMIT#{today()}", "sk": "COUNT"},
                          UpdateExpression="ADD n :one", ExpressionAttributeValues={":one": 1},
                          ReturnValues="UPDATED_NEW")
    if int(r["Attributes"]["n"]) > DAILY_LIMIT:
        raise ApiError("Se alcanzó el límite diario de uso de la demo. Probá de nuevo mañana.", 429)


# ---------------------------------------------------------------- Bedrock
def converse(system, messages, max_tokens=2500, temp=0.3):
    check_limit()
    for attempt in (0, 1):
        try:
            r = bedrock.converse(modelId=MODEL[0], system=[{"text": system}], messages=messages,
                                 inferenceConfig={"maxTokens": max_tokens, "temperature": temp})
            break
        except ClientError as e:
            code, msg = e.response["Error"]["Code"], str(e)
            if attempt == 0 and "inference profile" in msg and not MODEL[0].startswith("us."):
                MODEL[0] = "us." + MODEL[0]
                continue
            if code == "ThrottlingException":
                raise ApiError("Bedrock está limitando las llamadas (cuenta nueva). Revisá las cuotas de Service Quotas.", 503)
            if code in ("AccessDeniedException", "ResourceNotFoundException", "ValidationException"):
                raise ApiError(f"Bedrock respondió {code}: habilitá el modelo en la consola. ({msg[:160]})", 503)
            raise
    u = r.get("usage", {})
    USAGE["in"] += u.get("inputTokens", 0)
    USAGE["out"] += u.get("outputTokens", 0)
    return r["output"]["message"]["content"][0]["text"]


def parse_json(text):
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < a:
        raise ValueError("sin JSON")
    return json.loads(t[a:b + 1])


def jllm(prompt, content_pre=None, max_tokens=3000, temp=0.3):
    blocks = (content_pre or []) + [{"text": prompt}]
    last = None
    for _ in range(2):
        raw = converse(SYS + " Respondé SOLO con JSON válido.", [{"role": "user", "content": blocks}], max_tokens, temp)
        try:
            return parse_json(raw)
        except (ValueError, json.JSONDecodeError) as e:
            last = e
    raise ApiError(f"La IA devolvió una respuesta inválida, probá de nuevo. ({last})", 502)


def cost():
    return round(USAGE["in"] * PRICE_IN + USAGE["out"] * PRICE_OUT, 5)


# ---------------------------------------------------------------- extraccion
def docx_text(raw):
    z = zipfile.ZipFile(io.BytesIO(raw))
    xml = z.read("word/document.xml").decode("utf8", "ignore")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return _html.unescape(re.sub(r"<[^>]+>", "", xml))


def source_blocks(filename, raw):
    ext = filename.lower().rsplit(".", 1)[-1]
    if ext in ("txt", "md"):
        return [{"text": "MATERIAL:\n" + raw.decode("utf-8", "ignore")[:60000]}], "texto"
    if ext == "docx":
        return [{"text": "MATERIAL:\n" + docx_text(raw)[:60000]}], "docx"
    if ext == "pdf":
        return [{"document": {"format": "pdf", "name": "documento", "source": {"bytes": raw}}}], "pdf"
    if ext in ("png", "jpg", "jpeg", "webp"):
        text = ""
        try:
            r = textract.detect_document_text(Document={"Bytes": raw})
            text = "\n".join(b["Text"] for b in r["Blocks"] if b["BlockType"] == "LINE")
        except Exception as e:  # Textract no habilitado / imagen rara: seguimos con vision
            print("textract fallo:", e)
        if len(text) > 40:
            return [{"text": "MATERIAL (texto extraído con Amazon Textract):\n" + text[:60000]}], "textract"
        fmt = "jpeg" if ext in ("jpg", "jpeg") else ext
        return [{"image": {"format": fmt, "source": {"bytes": raw}}}], "vision"
    raise ApiError("Formato no soportado. Subí PDF, DOCX, TXT o una foto (JPG/PNG).")


# ---------------------------------------------------------------- dominio
def estado(m):
    if not m:
        return "pendiente", None
    t = m["ok"] + m["no"]
    sc = m["ok"] / t if t else 0
    if t >= 2 and sc >= 0.8:
        return "dominado", sc
    if sc < 0.5:
        return "debil", sc
    return "progreso", sc


def get_stats(uid):
    s = db_get(uid, "STATS") or {}
    s.setdefault("points", 0)
    s.setdefault("minutes", {})
    s.setdefault("lessons", [])
    s.setdefault("active", {})
    s.setdefault("ok", 0)
    s.setdefault("no", 0)
    return s


def touch(s):
    s["active"][str(today())] = 1
    for k in sorted(s["active"])[:-60]:
        del s["active"][k]


def save_stats(uid, s):
    s.pop("pk", None)
    s.pop("sk", None)
    db_put(uid, "STATS", s)


def record(uid, doc, concepto, ok):
    mast = (db_get(uid, "MASTERY") or {}).get("m", {})
    key = f"{doc}|{concepto.lower()[:60]}"
    m = mast.get(key) or {"doc": doc, "concepto": concepto, "ok": 0, "no": 0}
    m["ok" if ok else "no"] += 1
    mast[key] = m
    db_put(uid, "MASTERY", {"m": mast})
    s = get_stats(uid)
    s["ok" if ok else "no"] += 1
    if ok:
        s["points"] += 10
    touch(s)
    save_stats(uid, s)
    return estado(m)


def level_of(points):
    if points < 300:
        return "Principiante", 300
    if points < 1500:
        return "Constante", 1500
    return "Experta", max(points, 1500)


def streak(active):
    d, n = today(), 0
    if str(d) not in active:
        d -= timedelta(days=1)
    while str(d) in active:
        n += 1
        d -= timedelta(days=1)
    return n


def build_plan(prof, concepts, today_):
    exam = prof.get("exam_date")
    try:
        end = datetime.strptime(exam, "%Y-%m-%d").date()
        n = max(1, min(14, (end - today_).days + 1))
    except (TypeError, ValueError):
        end, n = None, 7
    order = {"debil": 0, "pendiente": 1, "progreso": 2, "dominado": 3}
    q = sorted(concepts, key=lambda c: (order[c["estado"]], c["score"] if c["score"] is not None else 0))
    if not q:
        return []
    mins = int(prof.get("daily_minutes") or 60)
    slot = max(15, mins // 2)
    plan, i = [], 0
    for d in range(n):
        day = today_ + timedelta(days=d)
        for hora in ("18:00", "20:00"):
            c = q[i % len(q)]
            i += 1
            if end and day == end and hora == "20:00":
                plan.append({"fecha": str(day), "hora": hora, "min": slot * 2, "tipo": "simulacro",
                             "titulo": "Simulacro: " + (prof.get("exam_name") or "examen"), "doc": c["doc"]})
                continue
            refuerzo = c["estado"] == "debil"
            plan.append({"fecha": str(day), "hora": hora, "min": slot,
                         "tipo": "refuerzo" if refuerzo else "repaso",
                         "titulo": ("Refuerzo: " if refuerzo else "Repaso: ") + c["nombre"], "doc": c["doc"]})
    return plan


def build_state(uid):
    prof = db_get(uid, "PROFILE") or {}
    docs = sorted(db_docs(uid), key=lambda d: d.get("created", ""), reverse=True)
    mast = (db_get(uid, "MASTERY") or {}).get("m", {})
    stats = get_stats(uid)
    concepts, summaries, total_lessons = [], [], 0
    for d in docs:
        done = sum(1 for k in stats["lessons"] if k.startswith(d["id"] + ":"))
        total_lessons += len(d.get("capitulos", []))
        cs = []
        for c in d.get("conceptos", []):
            st, sc = estado(mast.get(f"{d['id']}|{c['nombre'].lower()[:60]}"))
            item = {"doc": d["id"], "doc_title": d["titulo"], "nombre": c["nombre"],
                    "definicion": c.get("definicion", ""), "estado": st, "score": sc}
            concepts.append(item)
            cs.append(item)
        dom = sum(1 for c in cs if c["estado"] == "dominado")
        summaries.append({"id": d["id"], "titulo": d["titulo"], "tema": d.get("tema", ""),
                          "created": d.get("created"), "archivo": d.get("archivo", ""),
                          "capitulos": len(d.get("capitulos", [])), "lecciones_hechas": done,
                          "hechas": [int(k.split(":")[1]) for k in stats["lessons"] if k.startswith(d["id"] + ":")],
                          "conceptos": len(cs), "dominados": dom})
    td = today()
    week = [(str(td - timedelta(days=i)), int(stats["minutes"].get(str(td - timedelta(days=i)), 0))) for i in range(6, -1, -1)]
    lvl, nxt = level_of(int(stats["points"]))
    plan = build_plan(prof, concepts, td)
    weak = [c for c in concepts if c["estado"] == "debil"]
    pend = [c for c in concepts if c["estado"] == "pendiente"]
    if weak:
        rec = f"Reforzá «{weak[0]['nombre']}»: es el concepto que más te cuesta. Hacé los ejercicios de refuerzo."
    elif pend:
        rec = f"Seguí con «{pend[0]['nombre']}» (de «{pend[0]['doc_title']}»): todavía no lo practicaste."
    elif concepts:
        rec = "Vas muy bien. Hacé un simulacro para consolidar lo que ya dominás."
    else:
        rec = "Subí tu primer apunte para empezar."
    return {"profile": prof, "docs": summaries, "conceptos": concepts, "plan": plan, "recomendacion": rec,
            "stats": {"points": int(stats["points"]), "nivel": lvl, "meta": nxt,
                      "horas_semana": round(sum(m for _, m in week) / 60, 1), "semana": week,
                      "racha": streak(stats["active"]), "lecciones_hechas": len(stats["lessons"]),
                      "lecciones_total": total_lessons, "ok": stats["ok"], "no": stats["no"]}}


def get_doc(uid, doc_id):
    d = db_get(uid, f"DOC#{doc_id}")
    if not d:
        raise ApiError("No encontré ese apunte.", 404)
    return d


# ---------------------------------------------------------------- endpoints
def api_state(uid, b):
    return build_state(uid)


def api_profile(uid, b):
    p = db_get(uid, "PROFILE") or {}
    for k in ("name", "level", "goal", "exam_name", "exam_date", "daily_minutes", "emoji"):
        if k in b:
            p[k] = str(b[k])[:80]
    p.pop("pk", None)
    p.pop("sk", None)
    db_put(uid, "PROFILE", p)
    return {"ok": True, "profile": p}


def api_upload(uid, b):
    name = re.sub(r"[^\w.\- ]", "_", str(b.get("filename", "apunte.txt")))[:80]
    raw = base64.b64decode(b.get("data", ""))
    if not raw or len(raw) > 4_500_000:
        raise ApiError("Archivo vacío o demasiado grande (máx. 4,5 MB).")
    doc_id = uuid.uuid4().hex[:10]
    if BUCKET:
        s3.put_object(Bucket=BUCKET, Key=f"{uid}/{doc_id}/{name}", Body=raw)
    blocks, via = source_blocks(name, raw)
    a = jllm("""Analizá el material de estudio y devolvé SOLO un JSON con esta forma:
{"titulo":"título corto","tema":"materia o tema general",
"digest":"versión condensada y fiel del material con TODAS las definiciones, fórmulas, fechas, pasos y ejemplos importantes (máx. 900 palabras)",
"capitulos":[{"titulo":"...","resumen":"3 a 5 oraciones","puntos":["...","...","..."]}],
"conceptos":[{"nombre":"...","definicion":"1 a 2 oraciones"}]}
Reglas: 3 a 6 capítulos en el orden del material; 6 a 10 conceptos; usá solo información del material, no inventes.
Si el material está vacío o ilegible devolvé {"error":"ilegible"}.""", blocks, 3800)
    if a.get("error") or not a.get("capitulos"):
        raise ApiError("No pude leer ese material. Probá con otro archivo o una foto más nítida.", 422)
    conceptos = [c for c in a.get("conceptos", []) if c.get("nombre")][:10]
    lista = "\n".join(f"- {c['nombre']}: {c.get('definicion', '')}" for c in conceptos)
    p = jllm(f"""MATERIAL (resumen fiel):
{a.get('digest', '')[:9000]}

CONCEPTOS:
{lista}

Generá SOLO un JSON con esta forma:
{{"flashcards":[{{"frente":"pregunta corta","dorso":"respuesta corta","concepto":"nombre exacto de la lista"}}] (10 items),
"preguntas":[{{"pregunta":"...","opciones":["a","b","c","d"],"correcta":0,"explicacion":"por qué es correcta y por qué las otras no","concepto":"nombre exacto de la lista","dificultad":"facil|media|dificil"}}] (8 items, mezclá dificultades y la posición de la correcta),
"abiertas":[{{"pregunta":"...","respuesta_modelo":"...","concepto":"nombre exacto de la lista"}}] (2 items)}}""", None, 4000, 0.4)
    doc = {"id": doc_id, "titulo": a.get("titulo", name)[:90], "tema": a.get("tema", "")[:60], "archivo": name,
           "created": datetime.now(timezone.utc).isoformat(), "via": via, "digest": a.get("digest", "")[:9000],
           "capitulos": a["capitulos"][:6], "conceptos": conceptos,
           "flashcards": p.get("flashcards", [])[:12], "preguntas": p.get("preguntas", [])[:10],
           "abiertas": p.get("abiertas", [])[:3], "explain": {}}
    db_put(uid, f"DOC#{doc_id}", doc)
    s = get_stats(uid)
    s["points"] += 20
    touch(s)
    save_stats(uid, s)
    return {"doc": doc, "costo_usd": cost()}


def api_doc(uid, b):
    return {"doc": get_doc(uid, b.get("doc", ""))}


def api_delete(uid, b):
    table.delete_item(Key={"pk": f"U#{uid}", "sk": f"DOC#{b.get('doc', '')}"})
    return {"ok": True}


LEVELS = {
    "simple": "muy simple, como si se lo explicaras a alguien que nunca vio el tema: una analogía cotidiana, cero jerga",
    "intermedio": "claro y completo para un estudiante universitario de primer año, con un ejemplo concreto",
    "avanzado": "técnico y preciso, con matices, casos borde y relación con otros conceptos",
}


def api_explain(uid, b):
    d = get_doc(uid, b.get("doc", ""))
    level = b.get("level", "simple")
    if level not in LEVELS:
        raise ApiError("Nivel inválido")
    tema = str(b.get("tema", "")).strip()[:80]
    key = f"{level}|{tema.lower()}"
    cached = d.get("explain", {}).get(key)
    if cached:
        return {"texto": cached, "cache": True, "costo_usd": 0}
    ctx = d["digest"] + "\n" + "\n".join(f"{c['titulo']}: {c['resumen']}" for c in d["capitulos"])
    objetivo = f"el tema «{tema}»" if tema else "todo el material"
    texto = converse(SYS, [{"role": "user", "content": [{"text":
        f"MATERIAL:\n{ctx[:14000]}\n\nExplicá {objetivo} de forma {LEVELS[level]}. Usá solo lo que está en el material. "
        "Máximo 280 palabras, en párrafos cortos."}]}], 900, 0.4)
    d.setdefault("explain", {})[key] = texto
    d.pop("pk", None)
    d.pop("sk", None)
    db_put(uid, f"DOC#{d['id']}", d)
    return {"texto": texto, "cache": False, "costo_usd": cost()}


def api_chat(uid, b):
    msg = str(b.get("message", "")).strip()[:800]
    if not msg:
        raise ApiError("Escribí una pregunta.")
    docs = db_docs(uid)
    if b.get("doc") and b["doc"] != "all":
        docs = [d for d in docs if d["id"] == b["doc"]]
    if not docs:
        raise ApiError("Primero subí un apunte para poder preguntarle.")
    ctx = "\n\n".join(f"[Apunte: {d['titulo']}]\n{d['digest'][:5000]}" for d in docs[:5])[:24000]
    system = (SYS + "\nRespondés EXCLUSIVAMENTE con la información de los MATERIALES de abajo. "
              "Si la respuesta no está en los materiales, decí claramente: «No encontré eso en tus apuntes» y sugerí qué subir. "
              "No uses conocimiento externo. Respuesta breve (máx. 150 palabras). "
              "En la última línea escribí 'FUENTES: ' seguido de los títulos de apuntes usados, o 'FUENTES: ninguna'.\n\nMATERIALES:\n" + ctx)
    msgs = []
    for h in (b.get("history") or [])[-6:]:
        role = "user" if h.get("role") == "user" else "assistant"
        if msgs and msgs[-1]["role"] == role:
            continue
        if not msgs and role == "assistant":
            continue
        msgs.append({"role": role, "content": [{"text": str(h.get("text", ""))[:600]}]})
    if msgs and msgs[-1]["role"] == "user":
        msgs.pop()
    msgs.append({"role": "user", "content": [{"text": msg}]})
    raw = converse(system, msgs, 600, 0.2)
    m = re.search(r"FUENTES:\s*(.*)$", raw, re.S | re.I)
    fuentes = [] if not m or "ninguna" in m.group(1).lower() else [f.strip() for f in m.group(1).split(",") if f.strip()]
    texto = re.sub(r"\s*FUENTES:.*$", "", raw, flags=re.S | re.I).strip()
    s = get_stats(uid)
    touch(s)
    save_stats(uid, s)
    return {"respuesta": texto, "fuentes": fuentes, "costo_usd": cost()}


def api_quiz(uid, b):
    d = get_doc(uid, b.get("doc", ""))
    n = max(3, min(10, int(b.get("n", 6))))
    dif = b.get("dificultad", "mixta")
    st = build_state(uid)
    weak = [c["nombre"] for c in st["conceptos"] if c["doc"] == d["id"] and c["estado"] in ("debil", "pendiente")]
    foco = ("Poné el foco en estos conceptos que el estudiante todavía no domina: " + ", ".join(weak[:5])) if weak and b.get("foco", True) else ""
    nombres = ", ".join(c["nombre"] for c in d["conceptos"])
    p = jllm(f"""MATERIAL:
{d['digest'][:9000]}

Armá un examen de práctica NUEVO (distinto a los anteriores), dificultad {dif}. {foco}
Devolvé SOLO un JSON: {{"preguntas":[{{"pregunta":"...","opciones":["a","b","c","d"],"correcta":0,"explicacion":"...","concepto":"uno de: {nombres}","dificultad":"facil|media|dificil"}}] ({n} items, variá la posición de la correcta),
"abiertas":[{{"pregunta":"...","respuesta_modelo":"...","concepto":"uno de: {nombres}"}}] (1 item)}}""", None, 3500, 0.6)
    return {"preguntas": p.get("preguntas", [])[:n], "abiertas": p.get("abiertas", [])[:1], "costo_usd": cost()}


def api_answer(uid, b):
    st, sc = record(uid, b.get("doc", ""), str(b.get("concepto", ""))[:80], bool(b.get("ok")))
    return {"estado": st, "score": sc}


def api_grade(uid, b):
    p = jllm(f"""Corregí la respuesta de un estudiante.
PREGUNTA: {str(b.get('pregunta', ''))[:500]}
RESPUESTA MODELO: {str(b.get('respuesta_modelo', ''))[:800]}
RESPUESTA DEL ESTUDIANTE: {str(b.get('respuesta', ''))[:1200]}
Devolvé SOLO un JSON: {{"puntaje":0-10,"correcta":true|false,"feedback":"2 a 3 oraciones, empezá por lo que está bien","falto":["idea que faltó o estuvo mal"]}}""", None, 500, 0.2)
    ok = bool(p.get("correcta")) or float(p.get("puntaje", 0)) >= 6
    st, sc = record(uid, b.get("doc", ""), str(b.get("concepto", ""))[:80], ok)
    p["estado"], p["costo_usd"] = st, cost()
    return p


def api_reinforce(uid, b):
    st = build_state(uid)
    cs = [c for c in st["conceptos"] if (not b.get("doc") or c["doc"] == b["doc"])]
    weak = sorted([c for c in cs if c["estado"] == "debil"], key=lambda c: c["score"] or 0)
    if len(weak) < 3:
        weak += [c for c in cs if c["estado"] == "progreso"][:3 - len(weak)]
    if len(weak) < 3:
        weak += [c for c in cs if c["estado"] == "pendiente"][:3 - len(weak)]
    weak = weak[:3]
    if not weak:
        raise ApiError("Todavía no hay conceptos para reforzar. Subí un apunte y practicá un poco.")
    lista = "\n".join(f"- {c['nombre']}: {c['definicion']}" for c in weak)
    ctx = ""
    d = db_get(uid, f"DOC#{weak[0]['doc']}")
    if d:
        ctx = d["digest"][:6000]
    p = jllm(f"""El estudiante todavía no comprende bien estos conceptos:
{lista}

Contexto del material:
{ctx}

Para CADA concepto generá 3 ejercicios específicos y progresivos: nivel 1 "reconocer", nivel 2 "aplicar", nivel 3 "explicar con tus palabras".
Devolvé SOLO un JSON: {{"ejercicios":[{{"concepto":"nombre exacto","nivel":1,"tipo":"reconocer|aplicar|explicar","enunciado":"...","pista":"...","solucion":"..."}}]}}""", None, 3200, 0.5)
    return {"debiles": [{"concepto": c["nombre"], "doc": c["doc"], "estado": c["estado"], "score": c["score"]} for c in weak],
            "ejercicios": p.get("ejercicios", []), "costo_usd": cost()}


def api_lesson(uid, b):
    s = get_stats(uid)
    key = f"{b.get('doc')}:{int(b.get('idx', 0))}"
    if key not in s["lessons"]:
        s["lessons"].append(key)
        s["points"] += 25
    touch(s)
    save_stats(uid, s)
    return {"ok": True, "points": int(s["points"])}


def api_study(uid, b):
    mins = max(1, min(240, int(b.get("minutes", 0))))
    s = get_stats(uid)
    k = str(today())
    s["minutes"][k] = int(s["minutes"].get(k, 0)) + mins
    for old in sorted(s["minutes"])[:-30]:
        del s["minutes"][old]
    gained = round(mins * 100 / 60)
    s["points"] += gained
    touch(s)
    save_stats(uid, s)
    return {"puntos_ganados": gained, "points": int(s["points"])}


def api_speak(uid, b):
    check_limit()
    text = re.sub(r"[*_`#]", "", str(b.get("text", "")))[:1400]
    if not text:
        raise ApiError("Sin texto.")
    try:
        r = polly.synthesize_speech(Text=text, OutputFormat="mp3", VoiceId="Lupe", Engine="neural", LanguageCode="es-US")
    except ClientError:
        r = polly.synthesize_speech(Text=text, OutputFormat="mp3", VoiceId="Penelope")
    return {"audio": base64.b64encode(r["AudioStream"].read()).decode()}


ROUTES = {"/api/state": api_state, "/api/profile": api_profile, "/api/upload": api_upload, "/api/doc": api_doc,
          "/api/delete": api_delete, "/api/explain": api_explain, "/api/chat": api_chat, "/api/quiz": api_quiz,
          "/api/answer": api_answer, "/api/grade": api_grade, "/api/reinforce": api_reinforce,
          "/api/lesson": api_lesson, "/api/study": api_study, "/api/speak": api_speak}


def lambda_handler(event, context):
    http = event.get("requestContext", {}).get("http", {})
    method, path = http.get("method", "GET"), event.get("rawPath", "/")
    USAGE["in"] = USAGE["out"] = 0
    try:
        if method == "GET" and path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                return out(200, f.read(), "text/html")
        fn = ROUTES.get(path)
        if not fn:
            return out(404, {"error": "No existe"})
        hdr = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
        uid = re.sub(r"[^a-zA-Z0-9\-]", "", hdr.get("x-user", ""))[:48]
        if len(uid) < 8:
            raise ApiError("Falta el identificador de usuario.")
        body = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode()
        return out(200, fn(uid, json.loads(body or "{}")))
    except ApiError as e:
        return out(e.status, {"error": str(e)})
    except Exception as e:  # noqa
        print("ERROR", repr(e))
        return out(500, {"error": "Error interno: " + str(e)[:160]})

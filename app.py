"""AutoPrint v2 - multi-file upload, photos, N-up (many pages per sheet), stats."""
import math, os, re, sqlite3, subprocess, threading, time, uuid
from datetime import datetime
from functools import wraps
from flask import (Flask, request, jsonify, render_template,
                   send_from_directory, Response)
from pypdf import PdfReader, PdfWriter, PageObject, Transformation
from PIL import Image, ImageOps

# ------------------------- SETTINGS (edit these) -------------------------
PRINTER_NAME = ""             # "" = default printer, or exact printer name
SUMATRA_PATH = r"C:\Users\aware\AppData\Local\SumatraPDF\SumatraPDF.exe"
ADMIN_USER = "shop"
ADMIN_PASSWORD = "pavan123"  # CHANGE THIS
AUTO_PRINT = False            # True = print immediately without approval
RATE_BW = 2                   # Rs per printed sheet (black & white)
RATE_COLOR = 5                # Rs per printed sheet (colour)
MAX_MB = 25
DRY_RUN = True                # True = don't really print (testing)
# --------------------------------------------------------------------------

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(BASE, "uploads")
DB = os.path.join(BASE, "jobs.db")
os.makedirs(UPLOADS, exist_ok=True)
PAPER = {"A4": (595.28, 841.89), "A3": (841.89, 1190.55),
         "Letter": (612, 792), "Legal": (612, 1008)}
NUP = {1: (1, 1, 0), 2: (2, 1, 1), 4: (2, 2, 0), 6: (2, 3, 0), 9: (3, 3, 0)}  # cols, rows, landscape
IMG = (".jpg", ".jpeg", ".png", ".webp", ".bmp")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_MB * 1024 * 1024


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS prints(
        id TEXT PRIMARY KEY, name TEXT, filename TEXT, kind TEXT, pages_spec TEXT,
        page_count INTEGER, nup INTEGER, copies INTEGER, color INTEGER, duplex INTEGER,
        paper TEXT, total_sheets INTEGER, price INTEGER, status TEXT, note TEXT, created REAL)""")


def fp(x):
    return os.path.join(UPLOADS, x + ".pdf")


def cleanup(job_id):
    for x in (job_id, job_id + "_nup"):
        if os.path.exists(fp(x)):
            os.remove(fp(x))


def parse_pages(spec, total):
    spec = (spec or "").strip()
    if not spec:
        return list(range(1, total + 1))
    pages = []
    for part in spec.split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part.strip())
        if not m:
            raise ValueError("Invalid page range. Use like 1-5, 8")
        a = int(m[1]); b = int(m[2] or a)
        if a < 1 or b < a or b > total:
            raise ValueError(f"Pages must be between 1 and {total}")
        pages += range(a, b + 1)
    return sorted(set(pages))


def img_to_pdf(stream, out):
    im = ImageOps.exif_transpose(Image.open(stream)).convert("RGB")
    W, H = 1240, 1754  # A4 at 150 dpi
    if im.width > im.height:
        W, H = H, W
    im.thumbnail((W - 120, H - 120))
    page = Image.new("RGB", (W, H), "white")
    page.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
    page.save(out, "PDF", resolution=150)


def make_nup(src, pages, n, paper, out):
    cols, rows, land = NUP[n]
    pw, ph = PAPER[paper]
    if land:
        pw, ph = ph, pw
    r, w = PdfReader(src), PdfWriter()
    cw, ch, m = pw / cols, ph / rows, 8
    for i in range(0, len(pages), n):
        sheet = PageObject.create_blank_page(width=pw, height=ph)
        for k, p in enumerate(pages[i:i + n]):
            pg = r.pages[p - 1]
            sw, sh = float(pg.mediabox.width), float(pg.mediabox.height)
            s = min((cw - 2 * m) / sw, (ch - 2 * m) / sh)
            x = (k % cols) * cw + (cw - sw * s) / 2
            y = ph - (k // cols + 1) * ch + (ch - sh * s) / 2
            sheet.merge_transformed_page(pg, Transformation().scale(s).translate(x, y))
        w.add_page(sheet)
    with open(out, "wb") as f:
        w.write(f)


def admin_only(f):
    @wraps(f)
    def w(*a, **k):
        au = request.authorization
        if not au or au.username != ADMIN_USER or au.password != ADMIN_PASSWORD:
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="AutoPrint"'})
        return f(*a, **k)
    return w


# ----------------------------- customer side -----------------------------
@app.route("/")
def index():
    return render_template("index.html", rate_bw=RATE_BW, rate_color=RATE_COLOR)


@app.post("/api/upload")
def upload():
    f = request.files.get("file")
    name = (f.filename if f else "").lower()
    if not f or not name.endswith((".pdf",) + IMG):
        return jsonify(error="Only PDF or photo (JPG/PNG) allowed"), 400
    fid = uuid.uuid4().hex[:10]
    path = fp(fid)
    try:
        if name.endswith(".pdf"):
            f.save(path)
            r = PdfReader(path)
            if r.is_encrypted:
                raise ValueError("password protected PDF")
            n, kind = len(r.pages), "pdf"
            if n < 1:
                raise ValueError("empty PDF")
        else:
            img_to_pdf(f.stream, path)
            n, kind = 1, "image"
    except Exception as e:
        if os.path.exists(path):
            os.remove(path)
        return jsonify(error=f"Cannot read file: {e}"), 400
    return jsonify(file_id=fid, pages=n, filename=f.filename, kind=kind)


@app.post("/api/jobs")
def create_jobs():
    d = request.get_json(force=True)
    paper = d.get("paper") if d.get("paper") in PAPER else "A4"
    duplex = 1 if d.get("duplex") else 0
    name = (d.get("name") or "Customer")[:40]
    status = "approved" if AUTO_PRINT else "pending"
    rows = []
    for it in (d.get("items") or [])[:20]:
        fid = re.sub(r"[^a-f0-9]", "", it.get("file_id", ""))
        fname = (it.get("filename") or "file")[:80]
        if not fid or not os.path.exists(fp(fid)):
            return jsonify(error=f"{fname}: upload again"), 400
        total = len(PdfReader(fp(fid)).pages)
        try:
            pages = parse_pages(it.get("pages"), total)
            copies = max(1, min(int(it.get("copies", 1)), 100))
        except ValueError as e:
            return jsonify(error=f"{fname}: {e}"), 400
        nup = int(it.get("nup", 1)) if int(it.get("nup", 1)) in NUP else 1
        color = 1 if it.get("color") else 0
        tot = math.ceil(len(pages) / nup) * copies
        rows.append(dict(id=fid, name=name, filename=fname, kind="pdf", pages_spec=(it.get("pages") or "").strip(),
                         page_count=len(pages), nup=nup, copies=copies, color=color, duplex=duplex,
                         paper=paper, total_sheets=tot, price=tot * (RATE_COLOR if color else RATE_BW),
                         status=status, note="", created=time.time(), _pages=pages))
    if not rows:
        return jsonify(error="No files selected"), 400
    for r in rows:
        if r["nup"] > 1:
            make_nup(fp(r["id"]), r.pop("_pages"), r["nup"], paper, fp(r["id"] + "_nup"))
        r.pop("_pages", None)
        with db() as c:
            c.execute("INSERT INTO prints VALUES(:id,:name,:filename,:kind,:pages_spec,:page_count,:nup,"
                      ":copies,:color,:duplex,:paper,:total_sheets,:price,:status,:note,:created)", r)
    return jsonify(total_price=sum(r["price"] for r in rows),
                   jobs=[dict(id=r["id"], filename=r["filename"], price=r["price"]) for r in rows])


@app.get("/api/status")
def status():
    ids = [re.sub(r"[^a-f0-9]", "", i) for i in request.args.get("ids", "").split(",") if i]
    with db() as c:
        rows = c.execute(f"SELECT id,status,note FROM prints WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    return jsonify({r["id"]: dict(status=r["status"], note=r["note"]) for r in rows})


# ------------------------------ shop side --------------------------------
@app.route("/admin")
@admin_only
def admin():
    return render_template("admin.html")


@app.get("/admin/api/jobs")
@admin_only
def admin_jobs():
    with db() as c:
        rows = c.execute("SELECT * FROM prints ORDER BY created DESC LIMIT 80").fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/admin/api/stats")
@admin_only
def admin_stats():
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    sel = "SELECT COUNT(*) n, COALESCE(SUM(total_sheets),0) s, COALESCE(SUM(price),0) r FROM prints WHERE status='done'"
    with db() as c:
        a = c.execute(sel).fetchone()
        t = c.execute(sel + " AND created>=?", (today,)).fetchone()
        bw = c.execute(sel + " AND color=0").fetchone()["s"]
        col = c.execute(sel + " AND color=1").fetchone()["s"]
        p = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price),0) r FROM prints WHERE status='pending'").fetchone()
    return jsonify(sheets=a["s"], revenue=a["r"], jobs=a["n"], today_sheets=t["s"], today_revenue=t["r"],
                   today_jobs=t["n"], bw=bw, color=col, pending=p["n"], pending_value=p["r"])


@app.post("/admin/api/jobs/<job_id>/<action>")
@admin_only
def admin_action(job_id, action):
    new = {"approve": "approved", "reject": "rejected", "retry": "approved"}.get(action)
    if not new:
        return jsonify(error="bad action"), 400
    with db() as c:
        c.execute("UPDATE prints SET status=?, note='' WHERE id=?", (new, job_id))
    if new == "rejected":
        cleanup(job_id)
    return jsonify(ok=True)


@app.post("/admin/api/approve_all")
@admin_only
def approve_all():
    with db() as c:
        c.execute("UPDATE prints SET status='approved' WHERE status='pending'")
    return jsonify(ok=True)


@app.get("/admin/file/<job_id>")
@admin_only
def admin_file(job_id):
    return send_from_directory(UPLOADS, re.sub(r"[^a-f0-9]", "", job_id) + ".pdf")


# ---------------------------- print worker -------------------------------
def build_command(j):
    s = [f"{j['copies']}x"]
    nup_file = os.path.exists(fp(j["id"] + "_nup"))
    if j["pages_spec"] and not nup_file:
        s.append(j["pages_spec"].replace(" ", ""))
    s += ["color" if j["color"] else "monochrome", "duplex" if j["duplex"] else "simplex",
          f"paper={j['paper']}"]
    cmd = [SUMATRA_PATH] + (["-print-to", PRINTER_NAME] if PRINTER_NAME else ["-print-to-default"])
    return cmd + ["-print-settings", ",".join(s), "-silent", fp(j["id"] + "_nup" if nup_file else j["id"])]


def worker():
    while True:
        j = None
        try:
            with db() as c:
                j = c.execute("SELECT * FROM prints WHERE status='approved' ORDER BY created LIMIT 1").fetchone()
                if j:
                    c.execute("UPDATE prints SET status='printing' WHERE id=?", (j["id"],))
            if not j:
                time.sleep(1.5)
                continue
            cmd = build_command(j)
            print("PRINT:", " ".join(cmd))
            if DRY_RUN:
                time.sleep(3)
            else:
                subprocess.run(cmd, check=True, timeout=180)
                time.sleep(4)
            with db() as c:
                c.execute("UPDATE prints SET status='done' WHERE id=?", (j["id"],))
            cleanup(j["id"])
        except Exception as e:
            print("Print error:", e)
            if j:
                with db() as c:
                    c.execute("UPDATE prints SET status='failed', note=? WHERE id=?", (str(e)[:120], j["id"]))
            time.sleep(2)


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    app.run(host="0.0.0.0", port=5000)

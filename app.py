import hashlib
import os
import secrets
import sqlite3
import uuid
from functools import wraps
from pathlib import Path

from flask import (
    Flask, abort, flash, g, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from PIL import Image, ImageOps

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
DB_PATH = DATA_DIR / "scrapbook.db"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ALLOWED_EXT = {"jpg", "jpeg", "png", "webp", "gif", "heic", "heif"}
THUMB_WIDTH = 800

for d in (UPLOAD_DIR, THUMB_DIR):
    d.mkdir(parents=True, exist_ok=True)

try:  # HEIC (iPhone) support is optional
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    key_file = DATA_DIR / ".secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
    return key_file.read_text().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret_key(),
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookbooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    cover_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS looks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lookbook_id INTEGER NOT NULL REFERENCES lookbooks(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    caption TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_looks_lookbook ON looks(lookbook_id);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


with sqlite3.connect(DB_PATH) as _conn:
    _conn.executescript(SCHEMA)


# ---------- template filters ----------

@app.template_filter("hexhash")
def hexhash(row):
    """Uppercase hex hash of the record's timestamp (id mixed in so same-second uploads differ)."""
    raw = f"{row['created_at']}#{row['id']}".encode()
    return hashlib.sha1(raw).hexdigest()[:8].upper()


@app.template_filter("scatter")
def scatter(n):
    """Deterministic pseudo-random offsets for the scattered grid layout."""
    h = int(hashlib.md5(str(n).encode()).hexdigest(), 16)
    width = 62 + h % 34                 # 62–95% of the cell
    shift = (h >> 8) % (101 - width)    # horizontal offset within the cell
    drop = (h >> 16) % 140              # vertical drop in px
    return f"--w:{width}%;--x:{shift}%;--y:{drop}px"


# ---------- auth ----------

def is_admin():
    return not ADMIN_PASSWORD or session.get("admin") is True


@app.context_processor
def inject_auth():
    return {"is_admin": is_admin(), "auth_enabled": bool(ADMIN_PASSWORD)}


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if ADMIN_PASSWORD and secrets.compare_digest(
            request.form.get("password", ""), ADMIN_PASSWORD
        ):
            session["admin"] = True
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
        flash("비밀번호가 틀렸어요.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---------- helpers ----------

def get_lookbook(lb_id):
    lb = get_db().execute("SELECT * FROM lookbooks WHERE id = ?", (lb_id,)).fetchone()
    if lb is None:
        abort(404)
    return lb


def get_look(look_id):
    look = get_db().execute("SELECT * FROM looks WHERE id = ?", (look_id,)).fetchone()
    if look is None:
        abort(404)
    return look


def save_image(file_storage):
    """Save upload, fix EXIF rotation, and make a thumbnail. Returns stored filename."""
    ext = file_storage.filename.rsplit(".", 1)[-1].lower() if "." in file_storage.filename else ""
    if ext not in ALLOWED_EXT:
        return None
    try:
        img = Image.open(file_storage.stream)
        img = ImageOps.exif_transpose(img)
    except Exception:
        return None

    if ext == "gif":
        name = f"{uuid.uuid4().hex}.gif"
        file_storage.stream.seek(0)
        file_storage.save(UPLOAD_DIR / name)
    else:
        # store everything else as high-quality JPEG/PNG (HEIC -> JPEG)
        keep_png = ext == "png" and img.mode in ("RGBA", "LA", "P")
        name = f"{uuid.uuid4().hex}.{'png' if keep_png else 'jpg'}"
        out = img if keep_png else img.convert("RGB")
        if keep_png:
            out.save(UPLOAD_DIR / name, optimize=True)
        else:
            out.save(UPLOAD_DIR / name, quality=92, optimize=True)

    thumb = img.convert("RGB")
    thumb.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 3))
    thumb.save(THUMB_DIR / f"{Path(name).stem}.jpg", quality=85, optimize=True)
    return name


def delete_files(filename):
    for p in (UPLOAD_DIR / filename, THUMB_DIR / f"{Path(filename).stem}.jpg"):
        p.unlink(missing_ok=True)


# ---------- media ----------

@app.route("/media/<path:filename>")
def media(filename):
    return send_from_directory(UPLOAD_DIR, filename, max_age=60 * 60 * 24 * 365)


@app.route("/thumb/<path:filename>")
def thumb(filename):
    return send_from_directory(THUMB_DIR, f"{Path(filename).stem}.jpg", max_age=60 * 60 * 24 * 365)


@app.route("/healthz")
def healthz():
    return "ok"


# ---------- lookbooks ----------

@app.route("/")
def index():
    lookbooks = get_db().execute(
        """
        SELECT lb.*,
               (SELECT COUNT(*) FROM looks WHERE lookbook_id = lb.id) AS look_count,
               COALESCE(
                   (SELECT filename FROM looks WHERE id = lb.cover_id),
                   (SELECT filename FROM looks WHERE lookbook_id = lb.id ORDER BY id LIMIT 1)
               ) AS cover
        FROM lookbooks lb ORDER BY lb.created_at DESC, lb.id DESC
        """
    ).fetchall()
    return render_template("index.html", lookbooks=lookbooks)


@app.route("/new", methods=["GET", "POST"])
@admin_required
def new_lookbook():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        if not title:
            flash("제목을 입력해주세요.")
            return render_template("edit.html", lb=None)
        db = get_db()
        cur = db.execute(
            "INSERT INTO lookbooks (title, description) VALUES (?, ?)",
            (title, request.form.get("description", "").strip()),
        )
        db.commit()
        return redirect(url_for("lookbook", lb_id=cur.lastrowid))
    return render_template("edit.html", lb=None)


@app.route("/lb/<int:lb_id>")
def lookbook(lb_id):
    lb = get_lookbook(lb_id)
    looks = get_db().execute(
        "SELECT * FROM looks WHERE lookbook_id = ? ORDER BY id DESC", (lb_id,)
    ).fetchall()
    return render_template("lookbook.html", lb=lb, looks=looks)


@app.route("/lb/<int:lb_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_lookbook(lb_id):
    lb = get_lookbook(lb_id)
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        if not title:
            flash("제목을 입력해주세요.")
            return render_template("edit.html", lb=lb)
        db = get_db()
        db.execute(
            "UPDATE lookbooks SET title = ?, description = ? WHERE id = ?",
            (title, request.form.get("description", "").strip(), lb_id),
        )
        db.commit()
        return redirect(url_for("lookbook", lb_id=lb_id))
    return render_template("edit.html", lb=lb)


@app.route("/lb/<int:lb_id>/delete", methods=["POST"])
@admin_required
def delete_lookbook(lb_id):
    get_lookbook(lb_id)
    db = get_db()
    for row in db.execute("SELECT filename FROM looks WHERE lookbook_id = ?", (lb_id,)):
        delete_files(row["filename"])
    db.execute("DELETE FROM looks WHERE lookbook_id = ?", (lb_id,))
    db.execute("DELETE FROM lookbooks WHERE id = ?", (lb_id,))
    db.commit()
    flash("룩북을 삭제했어요.")
    return redirect(url_for("index"))


@app.route("/lb/<int:lb_id>/upload", methods=["POST"])
@admin_required
def upload(lb_id):
    get_lookbook(lb_id)
    files = [f for f in request.files.getlist("images") if f and f.filename]
    caption = request.form.get("caption", "").strip()
    db = get_db()
    saved, failed = 0, 0
    for f in files:
        name = save_image(f)
        if name:
            db.execute(
                "INSERT INTO looks (lookbook_id, filename, caption) VALUES (?, ?, ?)",
                (lb_id, name, caption),
            )
            saved += 1
        else:
            failed += 1
    db.commit()
    if saved:
        flash(f"{saved}장 올렸어요.")
    if failed:
        flash(f"{failed}장은 이미지가 아니라서 건너뛰었어요.")
    if not files:
        flash("이미지를 선택해주세요.")
    return redirect(url_for("lookbook", lb_id=lb_id))


# ---------- looks ----------

@app.route("/look/<int:look_id>/caption", methods=["POST"])
@admin_required
def update_caption(look_id):
    look = get_look(look_id)
    db = get_db()
    db.execute("UPDATE looks SET caption = ? WHERE id = ?",
               (request.form.get("caption", "").strip(), look_id))
    db.commit()
    return redirect(url_for("lookbook", lb_id=look["lookbook_id"]) + f"#look-{look_id}")


@app.route("/look/<int:look_id>/cover", methods=["POST"])
@admin_required
def set_cover(look_id):
    look = get_look(look_id)
    db = get_db()
    db.execute("UPDATE lookbooks SET cover_id = ? WHERE id = ?", (look_id, look["lookbook_id"]))
    db.commit()
    flash("커버로 지정했어요.")
    return redirect(url_for("lookbook", lb_id=look["lookbook_id"]))


@app.route("/look/<int:look_id>/delete", methods=["POST"])
@admin_required
def delete_look(look_id):
    look = get_look(look_id)
    db = get_db()
    db.execute("DELETE FROM looks WHERE id = ?", (look_id,))
    db.execute("UPDATE lookbooks SET cover_id = NULL WHERE cover_id = ?", (look_id,))
    db.commit()
    delete_files(look["filename"])
    return redirect(url_for("lookbook", lb_id=look["lookbook_id"]))


@app.errorhandler(413)
def too_large(_e):
    flash("파일이 너무 커요.")
    return redirect(request.referrer or url_for("index"))


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))

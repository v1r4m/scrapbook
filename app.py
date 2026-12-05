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


# ---------- database ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    caption TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)
        # migrate from the old lookbook/looks layout (folders removed)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "looks" in tables:
            conn.execute(
                "INSERT INTO items (id, filename, caption, created_at) "
                "SELECT id, filename, caption, created_at FROM looks ORDER BY id"
            )
            conn.execute("DROP TABLE looks")
        if "lookbooks" in tables:
            conn.execute("DROP TABLE lookbooks")


init_db()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def get_item(item_id):
    item = get_db().execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    return item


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
            return redirect(url_for("login"))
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
            return redirect(url_for("index"))
        flash("ACCESS DENIED — 비밀번호가 틀렸어요.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---------- images ----------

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
        # keep transparent PNGs, store everything else as high-quality JPEG (HEIC -> JPEG)
        keep_png = ext == "png" and img.mode in ("RGBA", "LA", "P")
        name = f"{uuid.uuid4().hex}.{'png' if keep_png else 'jpg'}"
        if keep_png:
            img.save(UPLOAD_DIR / name, optimize=True)
        else:
            img.convert("RGB").save(UPLOAD_DIR / name, quality=92, optimize=True)

    thumb = img.convert("RGB")
    thumb.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 3))
    thumb.save(THUMB_DIR / f"{Path(name).stem}.jpg", quality=85, optimize=True)
    return name


def delete_files(filename):
    for p in (UPLOAD_DIR / filename, THUMB_DIR / f"{Path(filename).stem}.jpg"):
        p.unlink(missing_ok=True)


@app.route("/media/<path:filename>")
def media(filename):
    return send_from_directory(UPLOAD_DIR, filename, max_age=60 * 60 * 24 * 365)


@app.route("/thumb/<path:filename>")
def thumb(filename):
    return send_from_directory(THUMB_DIR, f"{Path(filename).stem}.jpg", max_age=60 * 60 * 24 * 365)


@app.route("/healthz")
def healthz():
    return "ok"


# ---------- archive ----------

@app.route("/")
def index():
    items = get_db().execute("SELECT * FROM items ORDER BY id DESC").fetchall()
    return render_template("index.html", items=items)


@app.route("/upload", methods=["POST"])
@admin_required
def upload():
    files = [f for f in request.files.getlist("images") if f and f.filename]
    caption = request.form.get("caption", "").strip()
    db = get_db()
    saved, failed = 0, 0
    for f in files:
        name = save_image(f)
        if name:
            db.execute("INSERT INTO items (filename, caption) VALUES (?, ?)", (name, caption))
            saved += 1
        else:
            failed += 1
    db.commit()
    if saved:
        flash(f"{saved:03d} FILES ARCHIVED")
    if failed:
        flash(f"{failed}장은 이미지가 아니라서 건너뛰었어요.")
    if not files:
        flash("이미지를 선택해주세요.")
    return redirect(url_for("index"))


@app.route("/item/<int:item_id>/caption", methods=["POST"])
@admin_required
def update_caption(item_id):
    get_item(item_id)
    db = get_db()
    db.execute("UPDATE items SET caption = ? WHERE id = ?",
               (request.form.get("caption", "").strip(), item_id))
    db.commit()
    return redirect(url_for("index") + f"#item-{item_id}")


@app.route("/item/<int:item_id>/delete", methods=["POST"])
@admin_required
def delete_item(item_id):
    item = get_item(item_id)
    db = get_db()
    db.execute("DELETE FROM items WHERE id = ?", (item_id,))
    db.commit()
    delete_files(item["filename"])
    return redirect(url_for("index"))


@app.errorhandler(413)
def too_large(_e):
    flash("파일이 너무 커요.")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))

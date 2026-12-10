import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:
    genai = None
    genai_types = None

try:
    from PIL import Image
except ImportError:
    Image = None

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-in-production")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_PATH = os.path.join(BASE_DIR, "database.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "item_images")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MATCH_THRESHOLD = 60

STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "was", "are", "were", "it", "this",
    "that", "my", "near", "around", "inside", "outside", "found", "lost",
}

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


@contextmanager
def get_db_connection():
    """Yield a SQLite connection with Row factory and close it reliably."""
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(conn, table_name, column_name, column_def):
    """Add a column to an existing table if it is not yet present."""
    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name not in existing:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")


def init_db(seed=True):
    """Initialize SQLite schema and optionally seed sample campus items."""
    with get_db_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                location TEXT NOT NULL,
                date_reported TEXT NOT NULL,
                image_filename TEXT,
                verification_question TEXT,
                verification_answer TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                claimed_by INTEGER,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (claimed_by) REFERENCES users (id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_id INTEGER,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (item_id) REFERENCES items (id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS item_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lost_item_id INTEGER NOT NULL,
                found_item_id INTEGER NOT NULL,
                confidence INTEGER NOT NULL,
                explanation TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (lost_item_id, found_item_id),
                FOREIGN KEY (lost_item_id) REFERENCES items (id),
                FOREIGN KEY (found_item_id) REFERENCES items (id)
            )
            """
        )
        _ensure_column(conn, "items", "claimed_by", "INTEGER")
        _ensure_column(conn, "notifications", "item_id", "INTEGER")

    if seed:
        seed_sample_data()


def _get_or_create_sample_user(conn, name, email, password):
    """Return an existing user id for email or create a sample campus account."""
    existing = conn.execute(
        "SELECT id FROM users WHERE email = ?", (email,)
    ).fetchone()
    if existing:
        return existing["id"]
    cursor = conn.execute(
        "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
        (name, email, generate_password_hash(password)),
    )
    return cursor.lastrowid


def seed_sample_data():
    """Seed one Lost and one Found sample item only when the items table is empty."""
    with get_db_connection() as conn:
        item_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if item_count > 0:
            return

        lost_user_id = _get_or_create_sample_user(
            conn, "Maya Chen", "maya.chen@campus.edu", "demo-campus-pass"
        )
        found_user_id = _get_or_create_sample_user(
            conn, "Liam Patel", "liam.patel@campus.edu", "demo-campus-pass"
        )

        conn.execute(
            """
            INSERT INTO items (
                user_id, item_type, title, description, location,
                date_reported, image_filename, verification_question,
                verification_answer, status
            )
            VALUES (?, 'lost', ?, ?, ?, ?, NULL, NULL, NULL, 'open')
            """,
            (
                lost_user_id,
                "Blue Hydro Flask water bottle",
                "Insulated 32oz blue Hydro Flask water bottle with a mountain decal on the side.",
                "Main Library",
                "2026-12-09",
            ),
        )
        found_cursor = conn.execute(
            """
            INSERT INTO items (
                user_id, item_type, title, description, location,
                date_reported, image_filename, verification_question,
                verification_answer, status
            )
            VALUES (?, 'found', ?, ?, ?, ?, NULL, ?, ?, 'open')
            """,
            (
                found_user_id,
                "Blue Hydro Flask water bottle",
                "Blue insulated Hydro Flask water bottle left near the quiet study tables.",
                "Main Library",
                "2026-12-10",
                "What sticker is on the side of the bottle?",
                "Mountain",
            ),
        )
        found_item_id = found_cursor.lastrowid

    run_matching_for_item(found_item_id)


def login_required(view):
    """Redirect unauthenticated users to the login page."""
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def is_allowed_image(filename):
    """Return True if filename has an allowed image extension."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_uploaded_image(file_storage):
    """Validate and save an uploaded image with a unique timestamp prefix."""
    if not file_storage or not file_storage.filename:
        return None, None

    if not is_allowed_image(file_storage.filename):
        return None, "Unsupported image format. Please upload a PNG, JPG, JPEG, or WEBP file."

    ext = file_storage.filename.rsplit(".", 1)[1].lower()
    safe_name = secure_filename(file_storage.filename)
    if not safe_name or "." not in safe_name:
        safe_name = f"upload.{ext}"

    timestamp_prefix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    stored_filename = f"{timestamp_prefix}_{safe_name}"
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    file_storage.save(os.path.join(app.config["UPLOAD_FOLDER"], stored_filename))
    return stored_filename, None


def _tokenize(text):
    """Extract normalized non-stopword tokens from text."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [w for w in words if w not in STOP_WORDS]


def _text_similarity(text_a, text_b):
    """Compute a 0..1 similarity score combining token overlap and sequence ratio."""
    norm_a = " ".join(_tokenize(text_a))
    norm_b = " ".join(_tokenize(text_b))
    if not norm_a or not norm_b:
        return 0.0

    tokens_a = set(norm_a.split())
    tokens_b = set(norm_b.split())
    union = tokens_a | tokens_b
    jaccard = len(tokens_a & tokens_b) / len(union) if union else 0.0
    seq_ratio = SequenceMatcher(None, norm_a, norm_b).ratio()

    if norm_a == norm_b:
        return 1.0
    if norm_a in norm_b or norm_b in norm_a:
        return max(0.8, 0.65 * jaccard + 0.35 * seq_ratio)
    return 0.65 * jaccard + 0.35 * seq_ratio


def _dhash(pil_img, hash_size=8):
    """Compute a 64-bit difference hash integer for a Pillow image."""
    resized = pil_img.convert("L").resize((hash_size + 1, hash_size))
    pixels = list(resized.getdata())
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | int(pixels[row_start + col] > pixels[row_start + col + 1])
    return bits


def _average_rgb(pil_img):
    """Compute mean (R, G, B) tuple for a small thumbnail of the image."""
    thumb = pil_img.convert("RGB").resize((16, 16))
    pixels = list(thumb.getdata())
    count = len(pixels)
    return (
        sum(p[0] for p in pixels) / count,
        sum(p[1] for p in pixels) / count,
        sum(p[2] for p in pixels) / count,
    )


def _image_similarity(path_a, path_b):
    """Compare two image files with Pillow dHash and RGB color similarity (0..1)."""
    if Image is None or not path_a or not path_b:
        return None
    if not os.path.isfile(path_a) or not os.path.isfile(path_b):
        return None

    try:
        with Image.open(path_a) as img_a, Image.open(path_b) as img_b:
            hash_a = _dhash(img_a)
            hash_b = _dhash(img_b)
            hamming = (hash_a ^ hash_b).bit_count()
            dhash_sim = 1.0 - (hamming / 64.0)

            rgb_a = _average_rgb(img_a)
            rgb_b = _average_rgb(img_b)
            rgb_dist = sum(abs(a - b) for a, b in zip(rgb_a, rgb_b)) / (3.0 * 255.0)
            color_sim = 1.0 - rgb_dist
            return max(0.0, min(1.0, 0.6 * dhash_sim + 0.4 * color_sim))
    except Exception:
        return None


def _item_image_path(item):
    """Return full path for an item's uploaded image if present."""
    filename = item["image_filename"] if item else None
    if not filename:
        return None
    return os.path.join(app.config["UPLOAD_FOLDER"], filename)


def _compare_with_fallback(lost_item, found_item):
    """Built-in lightweight similarity engine returning normalized confidence & explanation."""
    title_sim = _text_similarity(lost_item["title"], found_item["title"])
    desc_sim = _text_similarity(lost_item["description"], found_item["description"])
    loc_sim = _text_similarity(lost_item["location"], found_item["location"])

    img_sim = _image_similarity(
        _item_image_path(lost_item),
        _item_image_path(found_item),
    )

    if img_sim is not None:
        raw_score = (0.35 * title_sim) + (0.25 * desc_sim) + (0.20 * loc_sim) + (0.20 * img_sim)
    else:
        raw_score = (0.45 * title_sim) + (0.30 * desc_sim) + (0.25 * loc_sim)

    confidence = max(0, min(100, round(raw_score * 100)))

    signals = []
    if title_sim >= 0.55:
        signals.append("similar item titles")
    if desc_sim >= 0.35:
        signals.append("matching description keywords")
    if loc_sim >= 0.55:
        signals.append(f"overlapping location ({found_item['location']})")
    if img_sim is not None and img_sim >= 0.65:
        signals.append("consistent visual photo features")

    if signals:
        explanation = f"Detected {', '.join(signals)}."
    elif confidence >= 40:
        explanation = "Partial overlap found across item details and campus location."
    else:
        explanation = "Limited similarity between the reported titles, descriptions, and locations."

    return {"confidence": confidence, "explanation": explanation}


def _load_gemini_image_part(image_path):
    """Load an image into a Pillow Image or Gemini Part when available."""
    if not image_path or not os.path.isfile(image_path):
        return None

    if Image is not None:
        try:
            with Image.open(image_path) as img:
                copy = img.convert("RGB")
                copy.thumbnail((512, 512))
                return copy
        except Exception:
            return None

    if genai_types is not None:
        ext = image_path.rsplit(".", 1)[-1].lower()
        mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
        try:
            with open(image_path, "rb") as f:
                return genai_types.Part.from_bytes(data=f.read(), mime_type=mime)
        except Exception:
            return None
    return None


def _compare_with_gemini(lost_item, found_item):
    """Use Gemini 2.5 Flash to score match confidence and explain in one sentence."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or genai is None:
        return None

    prompt = (
        "Compare this Lost campus item and Found campus item to determine if they are the same item.\n"
        f"LOST ITEM -> Title: {lost_item['title']} | Description: {lost_item['description']} | "
        f"Location: {lost_item['location']} | Date: {lost_item['date_reported']}\n"
        f"FOUND ITEM -> Title: {found_item['title']} | Description: {found_item['description']} | "
        f"Location: {found_item['location']} | Date: {found_item['date_reported']}\n"
        "Respond strictly with JSON containing integer 'confidence' (0-100) and a short one-sentence 'explanation'."
    )

    contents = [prompt]
    for path in (_item_image_path(lost_item), _item_image_path(found_item)):
        part = _load_gemini_image_part(path)
        if part is not None:
            contents.append(part)

    try:
        client = genai.Client(api_key=api_key)
        config = None
        if genai_types is not None:
            config = genai_types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            )
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
            config=config,
        )
        raw_text = (response.text or "").strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL)
        parsed = json.loads(raw_text)
        confidence = max(0, min(100, int(round(float(parsed["confidence"])))))
        explanation = str(parsed.get("explanation", "")).strip()
        if not explanation:
            explanation = "AI comparison completed across item descriptions and attributes."
        return {"confidence": confidence, "explanation": explanation}
    except Exception:
        return None


def compare_items(lost_item, found_item):
    """Compare a Lost item and Found item using Gemini if configured, else built-in fallback."""
    gemini_result = _compare_with_gemini(lost_item, found_item)
    if gemini_result is not None:
        return gemini_result
    return _compare_with_fallback(lost_item, found_item)


def run_matching_for_item(item_id):
    """Compare a newly reported open item against open opposite-type reports and notify >= 60%."""
    matches_created = 0
    with get_db_connection() as conn:
        source_item = conn.execute(
            "SELECT * FROM items WHERE id = ? AND status = 'open'", (item_id,)
        ).fetchone()
        if source_item is None:
            return 0

        opposite_type = "found" if source_item["item_type"] == "lost" else "lost"
        candidates = conn.execute(
            "SELECT * FROM items WHERE item_type = ? AND status = 'open' AND id != ?",
            (opposite_type, item_id),
        ).fetchall()

        for candidate in candidates:
            lost_item, found_item = (
                (source_item, candidate)
                if source_item["item_type"] == "lost"
                else (candidate, source_item)
            )
            already_notified = conn.execute(
                "SELECT id FROM item_matches WHERE lost_item_id = ? AND found_item_id = ?",
                (lost_item["id"], found_item["id"]),
            ).fetchone()
            if already_notified:
                continue

            result = compare_items(lost_item, found_item)
            confidence = result["confidence"]
            if confidence < MATCH_THRESHOLD:
                continue

            conn.execute(
                """
                INSERT INTO item_matches (lost_item_id, found_item_id, confidence, explanation)
                VALUES (?, ?, ?, ?)
                """,
                (lost_item["id"], found_item["id"], confidence, result["explanation"]),
            )
            conn.execute(
                """
                INSERT INTO notifications (user_id, item_id, message)
                VALUES (?, ?, ?)
                """,
                (
                    lost_item["user_id"],
                    found_item["id"],
                    (
                        f"AI Match Alert ({confidence}% confidence): Found item "
                        f"'{found_item['title']}' at {found_item['location']} may match "
                        f"your lost item '{lost_item['title']}'."
                    ),
                ),
            )
            conn.execute(
                """
                INSERT INTO notifications (user_id, item_id, message)
                VALUES (?, ?, ?)
                """,
                (
                    found_item["user_id"],
                    lost_item["id"],
                    (
                        f"AI Match Alert ({confidence}% confidence): Lost item "
                        f"'{lost_item['title']}' at {lost_item['location']} may match "
                        f"your found item '{found_item['title']}'."
                    ),
                ),
            )
            matches_created += 1

    return matches_created


def handle_item_report(item_type, template_name):
    """Handle GET/POST item reporting for lost and found submissions."""
    if request.method == "GET":
        return render_template(template_name, form_data={})

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    location = request.form.get("location", "").strip()
    date_reported = request.form.get("date_reported", "").strip()
    verification_question = request.form.get("verification_question", "").strip()
    verification_answer = request.form.get("verification_answer", "").strip()

    form_data = {
        "title": title,
        "description": description,
        "location": location,
        "date_reported": date_reported,
        "verification_question": verification_question,
        "verification_answer": verification_answer,
    }

    if not title or not description or not location or not date_reported:
        flash("Please complete all required item fields.", "error")
        return render_template(template_name, form_data=form_data)

    if item_type == "found" and (not verification_question or not verification_answer):
        flash("Please provide both a secret verification question and expected answer.", "error")
        return render_template(template_name, form_data=form_data)

    image_filename, upload_error = save_uploaded_image(request.files.get("photo"))
    if upload_error:
        flash(upload_error, "error")
        return render_template(template_name, form_data=form_data)

    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO items (
                user_id, item_type, title, description, location,
                date_reported, image_filename, verification_question,
                verification_answer, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                item_type,
                title,
                description,
                location,
                date_reported,
                image_filename,
                verification_question if item_type == "found" else None,
                verification_answer if item_type == "found" else None,
                "open",
            ),
        )
        new_item_id = cursor.lastrowid

    match_count = run_matching_for_item(new_item_id)
    report_label = "Lost item" if item_type == "lost" else "Found item"
    if match_count > 0:
        flash(
            f"{report_label} report published! {match_count} potential match(es) detected — check your notifications.",
            "success",
        )
    else:
        flash(f"{report_label} report published successfully!", "success")
    return redirect(url_for("home"))


@app.context_processor
def inject_notifications():
    """Provide user notifications and unread count to all templates."""
    user_id = session.get("user_id")
    if not user_id:
        return {"user_notifications": [], "unread_count": 0}

    with get_db_connection() as conn:
        notifications = conn.execute(
            """
            SELECT id, item_id, message, is_read, created_at
            FROM notifications
            WHERE user_id = ?
            ORDER BY is_read ASC, id DESC
            LIMIT 15
            """,
            (user_id,),
        ).fetchall()
        unread_count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (user_id,),
        ).fetchone()[0]
    return {"user_notifications": notifications, "unread_count": unread_count}


init_db()


@app.route("/")
def home():
    with get_db_connection() as conn:
        lost_items = conn.execute(
            """
            SELECT id, title, description, location, date_reported, image_filename, status
            FROM items
            WHERE item_type = 'lost'
            ORDER BY id DESC
            """
        ).fetchall()
        found_items = conn.execute(
            """
            SELECT id, title, description, location, date_reported, image_filename, status
            FROM items
            WHERE item_type = 'found'
            ORDER BY id DESC
            """
        ).fetchall()
    return render_template("index.html", lost_items=lost_items, found_items=found_items)


@app.route("/submit-lost-item", methods=["GET", "POST"])
@login_required
def submit_lost_item():
    return handle_item_report("lost", "lost_item_form.html")


@app.route("/submit-found-item", methods=["GET", "POST"])
@login_required
def submit_found_item():
    return handle_item_report("found", "found_item_form.html")


@app.route("/item/<int:item_id>", methods=["GET", "POST"])
@login_required
def item_detail(item_id):
    with get_db_connection() as conn:
        item = conn.execute(
            """
            SELECT items.*, users.name AS reporter_name, users.email AS reporter_email
            FROM items
            JOIN users ON items.user_id = users.id
            WHERE items.id = ?
            """,
            (item_id,),
        ).fetchone()
        if item is None:
            abort(404)

        if request.method == "POST":
            if item["item_type"] != "found":
                flash("Ownership verification applies only to Found item reports.", "error")
                return redirect(url_for("item_detail", item_id=item_id))

            if item["status"] == "Claimed / Verified":
                flash("This item has already been claimed and verified.", "error")
                return redirect(url_for("item_detail", item_id=item_id))

            submitted_answer = request.form.get("verification_answer", "").strip()
            expected_answer = (item["verification_answer"] or "").strip()

            if submitted_answer and submitted_answer.casefold() == expected_answer.casefold():
                claimer_id = session["user_id"]
                claimer = conn.execute(
                    "SELECT name, email FROM users WHERE id = ?", (claimer_id,)
                ).fetchone()
                conn.execute(
                    "UPDATE items SET status = 'Claimed / Verified', claimed_by = ? WHERE id = ?",
                    (claimer_id, item_id),
                )
                claimer_desc = (
                    f"{claimer['name']} ({claimer['email']})" if claimer else "a verified student"
                )
                conn.execute(
                    """
                    INSERT INTO notifications (user_id, item_id, message)
                    VALUES (?, ?, ?)
                    """,
                    (
                        item["user_id"],
                        item_id,
                        f"Your found item '{item['title']}' has been Claimed / Verified by {claimer_desc}.",
                    ),
                )
                flash("Ownership verified! Status updated to Claimed / Verified.", "success")
                return redirect(url_for("item_detail", item_id=item_id))

            flash(
                "Incorrect verification answer. Please try again; item status remains unchanged.",
                "error",
            )

        opposite_type = "found" if item["item_type"] == "lost" else "lost"
        candidates = conn.execute(
            """
            SELECT id, user_id, item_type, title, description, location, date_reported, image_filename, status
            FROM items
            WHERE item_type = ? AND status = 'open' AND id != ?
            ORDER BY id DESC
            """,
            (opposite_type, item_id),
        ).fetchall()

    matched_candidates = []
    for candidate in candidates:
        lost_item, found_item = (
            (item, candidate) if item["item_type"] == "lost" else (candidate, item)
        )
        result = compare_items(lost_item, found_item)
        matched_candidates.append(
            {
                "id": candidate["id"],
                "title": candidate["title"],
                "location": candidate["location"],
                "date_reported": candidate["date_reported"],
                "image_filename": candidate["image_filename"],
                "status": candidate["status"],
                "confidence": result["confidence"],
                "explanation": result["explanation"],
            }
        )

    matched_candidates.sort(key=lambda c: c["confidence"], reverse=True)
    top_matches = matched_candidates[:5]

    can_view_finder_contact = (
        item["item_type"] == "found"
        and item["status"] == "Claimed / Verified"
        and session.get("user_id") in (item["claimed_by"], item["user_id"])
    )

    return render_template(
        "item_detail.html",
        item=item,
        top_matches=top_matches,
        can_view_finder_contact=can_view_finder_contact,
    )


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def mark_notification_read(notification_id):
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?",
            (notification_id, session["user_id"]),
        )

    next_target = request.form.get("next", "")
    if next_target and next_target.startswith("/") and not next_target.startswith("//"):
        return redirect(next_target)
    if request.referrer:
        parsed = urlparse(request.referrer)
        if parsed.netloc == request.host and parsed.path.startswith("/"):
            return redirect(parsed.path)
    return redirect(url_for("home"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("home"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not name or not email or not password:
            flash("Please fill in your name, email, and password.", "error")
            return render_template("register.html", name=name, email=email)

        password_hash = generate_password_hash(password)
        try:
            with get_db_connection() as conn:
                conn.execute(
                    "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                    (name, email, password_hash),
                )
        except sqlite3.IntegrityError:
            flash("An account with that email already exists.", "error")
            return render_template("register.html", name=name, email=email)

        flash("Registration successful! Please log in.", "success")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return redirect(url_for("home"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not email or not password:
            flash("Please enter both your email and password.", "error")
            return render_template("login.html", email=email)

        with get_db_connection() as conn:
            user = conn.execute(
                "SELECT id, name, email, password_hash FROM users WHERE email = ?",
                (email,),
            ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Invalid email or password.", "error")
            return render_template("login.html", email=email)

        session["user_id"] = user["id"]
        session["user_name"] = user["name"]
        flash(f"Welcome back, {user['name']}!", "success")
        return redirect(url_for("home"))

    return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("home"))


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

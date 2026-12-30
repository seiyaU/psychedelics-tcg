import os
import re
from io import BytesIO
import click
import psycopg
from contextlib import closing
from psycopg.rows import dict_row
from flask import Flask, abort, jsonify, render_template, request, send_file, redirect, url_for, session
from PIL import Image, UnidentifiedImageError
from create_card import BASE_DIR, CARD_SIZE, create_card
from uuid import uuid4
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from hashlib import sha256
from secrets import compare_digest
from itsdangerous import BadData, URLSafeTimedSerializer
from datetime import timedelta
from functools import wraps
from secrets import token_urlsafe
from flask_limiter import Limiter
from werkzeug.security import check_password_hash


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.config.update(
    SECRET_KEY=os.environ.get("FLASK_SECRET_KEY"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("ADMIN_COOKIE_SECURE", "1") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
    SESSION_REFRESH_EACH_REQUEST=False,
)
limiter = Limiter(
    key_func=lambda: "admin-login",
    app=app,
    storage_uri="memory://",
)
CARD_CREATION_ENABLED = os.environ.get("ENABLE_CARD_CREATION") == "1"
CARD_BUCKET = "card-images"
pending_preview = None

@app.cli.command("init-db")
def init_db():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise click.ClickException("Set DATABASE_URL before running init-db.")

    try:
        with psycopg.connect(database_url, connect_timeout=10) as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS cards (
                    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                    atk INTEGER NOT NULL CHECK (atk BETWEEN 0 AND 9999),
                    def INTEGER NOT NULL CHECK (def BETWEEN 0 AND 9999),
                    hp INTEGER NOT NULL CHECK (hp BETWEEN 1 AND 9999),
                    flavor_text TEXT,
                    image_path TEXT NOT NULL UNIQUE
                )
            """)
    except psycopg.Error as error:
        raise click.ClickException(
            f"Could not initialise the Neon database ({type(error).__name__})."
        ) from error

    click.echo("Neon database ready: cards table exists.")

@app.get("/")
def home():
    return redirect(url_for("gallery"))

@app.get("/create")
def create_card_page():
    if not CARD_CREATION_ENABLED:
        abort(404)

    return send_file(BASE_DIR / "create-card.html")

def require_card_invite():
    if not CARD_CREATION_ENABLED:
        abort(404)

    expected = os.environ.get("CARD_INVITE_CODE")
    if not expected:
        abort(503, description="Card submissions are unavailable.")

    submitted = request.headers.get("X-Card-Invite", "")
    if not compare_digest(expected.encode(), submitted.encode()):
        abort(403)


def preview_serializer():
    secret = os.environ.get("CARD_PREVIEW_SECRET")
    if not secret:
        abort(503, description="Card previews are unavailable.")

    return URLSafeTimedSerializer(secret, salt="card-preview")


@app.get("/create-card.js")
def create_card_script():
    return send_file(BASE_DIR / "create-card.js")


@app.get("/style.css")
def card_styles():
    return send_file(BASE_DIR / "style.css")


@app.post("/cards/preview")
def preview_card():
    require_card_invite()
    artwork = request.files.get("artwork")
    name = request.form.get("name", "").strip()
    flavor_text = request.form.get("flavor_text", "").strip()
    spotify_url = request.form.get("spotify_url", "").strip()

    if spotify_url:
        match = re.fullmatch(
            r"https://open\.spotify\.com/(track|album|playlist)/"
            r"([A-Za-z0-9]{22})(?:\?[^#\s]*)?",
            spotify_url,
        )
        if not match:
            return jsonify(
                error="Enter a Spotify track, album or playlist link."
            ), 400

        content_type, content_id = match.groups()
        spotify_url = f"https://open.spotify.com/{content_type}/{content_id}"

    if not name or artwork is None:
        return jsonify(error="Enter a card name and choose an image."), 400

    if len(name) > 80 or len(flavor_text) > 240:
        return jsonify(error="Use a shorter card name or flavor text."), 400

    try:
        atk = int(request.form.get("atk", ""))
        defense = int(request.form.get("defense", ""))
        hp = int(request.form.get("hp", ""))
    except ValueError:
        return jsonify(error="ATK, DEF and HP must be whole numbers."), 400

    if not (0 <= atk <= 9999 and 0 <= defense <= 9999 and 1 <= hp <= 9999):
        return jsonify(error="Use ATK and DEF from 0–9999, and HP from 1–9999."), 400

    try:
        with Image.open(artwork.stream) as image:
            if image.format != "PNG" or image.size != CARD_SIZE:
                return jsonify(error="The crop must be a 768 × 1024 PNG."), 400
            image.verify()
    except (OSError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
        return jsonify(error="Could not read the cropped PNG."), 400

    artwork.stream.seek(0)

    try:
        completed_card = create_card(
            artwork.stream, name, atk, defense, hp, flavor_text,
        )
    except ValueError as error:
        return jsonify(error=str(error)), 400

    
    output = BytesIO()
    completed_card.save(output, format="PNG")
    png = output.getvalue()

    preview_token = preview_serializer().dumps({
        "id": uuid4().hex,
        "values": [name, atk, defense, hp, flavor_text or None, spotify_url or None],
        "png_sha256": sha256(png).hexdigest(),
    })

    response = send_file(BytesIO(png), mimetype="image/png")
    response.headers["X-Preview-ID"] = preview_token
    response.headers["Cache-Control"] = "no-store"
    return response

def card_storage():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["AWS_ENDPOINT_URL_S3"],
        region_name=os.environ["AWS_REGION"],
        aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": "path"}),
    )

@app.post("/cards")
def save_card():
    require_card_invite()

    token = request.form.get("preview_id", "")
    artwork = request.files.get("completed_png")

    try:
        preview = preview_serializer().loads(token, max_age=30 * 60)
    except BadData:
        return jsonify(error="Generate a new preview before submitting."), 409

    if artwork is None:
        return jsonify(error="The completed card image is missing."), 400

    png = artwork.read()
    if not compare_digest(sha256(png).hexdigest(), preview["png_sha256"]):
        return jsonify(error="The image does not match the preview."), 400

    image_path = f"cards/{preview['id']}.png"

    try:
        card_storage().put_object(
            Bucket=CARD_BUCKET,
            Key=image_path,
            Body=png,
            ContentType="image/png",
        )

        with psycopg.connect(
            os.environ["DATABASE_URL"], connect_timeout=10,
        ) as connection:
            connection.execute(
                """
                INSERT INTO public.cards
                    (name, atk, def, hp, flavor_text, spotify_url, image_path,
                     review_status, gallery_visible)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', FALSE)
                ON CONFLICT (image_path) DO NOTHING
                """,
                (*preview["values"], image_path),
            )
            card_id = connection.execute(
                "SELECT id FROM public.cards WHERE image_path = %s",
                (image_path,),
            ).fetchone()[0]

    except (KeyError, BotoCoreError, ClientError, psycopg.Error) as error:
        app.logger.error("Card submission failed: %s", type(error).__name__)
        return jsonify(error="Could not submit the card. Try again."), 500

    return jsonify(id=card_id, image_path=image_path)

@app.get("/gallery")
def gallery():
    with psycopg.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=10,
        row_factory=dict_row,
    ) as connection:
        cards = connection.execute(
            """
            SELECT id, name, atk, def, hp
            FROM public.cards
            WHERE review_status = 'approved'
              AND gallery_visible IS TRUE
            ORDER BY id DESC
            """
        ).fetchall()

    return render_template("gallery.html", cards=cards)


@app.get("/gallery/cards/<int:card_id>/image")
def gallery_card_image(card_id):
    with psycopg.connect(
        os.environ["DATABASE_URL"], connect_timeout=10,
    ) as connection:
        row = connection.execute(
            """
            SELECT image_path
            FROM public.cards
            WHERE id = %s
              AND review_status = 'approved'
              AND gallery_visible IS TRUE
            """,
            (card_id,),
        ).fetchone()

    if row is None:
        abort(404)

    response = card_storage().get_object(Bucket=CARD_BUCKET, Key=row[0])
    with closing(response["Body"]) as body:
        png = body.read()

    image_response = send_file(BytesIO(png), mimetype="image/png")
    image_response.headers["Cache-Control"] = "no-store"
    return image_response

def admin_required(view):
    @wraps(view)
    def protected_view(*args, **kwargs):
        if session.get("is_admin") is not True:
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)

    return protected_view


def check_admin_form():
    expected = session.get("csrf_token", "")
    submitted = request.form.get("csrf_token", "")

    if not expected or not compare_digest(expected.encode(), submitted.encode()):
        abort(400, description="Reload the page and try again.")


@app.after_request
def prevent_admin_caching(response):
    if request.path.startswith("/admin/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/admin/login")
def admin_login():
    if not app.secret_key or not os.environ.get("ADMIN_PASSWORD_HASH"):
        abort(503, description="Admin login is not configured.")

    if "csrf_token" not in session:
        session["csrf_token"] = token_urlsafe(32)

    return render_template("admin_login.html")


@app.post("/admin/login")
@limiter.limit("5 per minute")
def admin_sign_in():
    password_hash = os.environ.get("ADMIN_PASSWORD_HASH")
    if not app.secret_key or not password_hash:
        abort(503, description="Admin login is not configured.")

    check_admin_form()
    password = request.form.get("password", "")

    if len(password) > 256 or not check_password_hash(password_hash, password):
        return render_template("admin_login.html", error="Incorrect password."), 401

    session.clear()
    session.permanent = True
    session["is_admin"] = True
    session["csrf_token"] = token_urlsafe(32)
    return redirect(url_for("admin_cards"), code=303)


@app.post("/admin/logout")
@admin_required
def admin_sign_out():
    check_admin_form()
    session.clear()
    return redirect(url_for("admin_login"), code=303)


@app.get("/admin/cards")
@admin_required
def admin_cards():
    with psycopg.connect(
        os.environ["DATABASE_URL"], connect_timeout=10, row_factory=dict_row,
    ) as connection:
        cards = connection.execute(
            """
            SELECT id, name, atk, def, hp, flavor_text, spotify_url,
                   review_status, gallery_visible
            FROM public.cards
            ORDER BY (review_status = 'pending') DESC, id DESC
            """
        ).fetchall()

    return render_template("admin_cards.html", cards=cards)


@app.get("/admin/cards/<int:card_id>/image")
@admin_required
def admin_card_image(card_id):
    with psycopg.connect(
        os.environ["DATABASE_URL"], connect_timeout=10,
    ) as connection:
        row = connection.execute(
            "SELECT image_path FROM public.cards WHERE id = %s",
            (card_id,),
        ).fetchone()

    if row is None:
        abort(404)

    response = card_storage().get_object(Bucket=CARD_BUCKET, Key=row[0])
    with closing(response["Body"]) as body:
        return send_file(BytesIO(body.read()), mimetype="image/png")


@app.post("/admin/cards/<int:card_id>/<action>")
@admin_required
def admin_card_action(card_id, action):
    check_admin_form()

    if action == "approve":
        query = """
            UPDATE public.cards
            SET review_status = 'approved', gallery_visible = FALSE
            WHERE id = %s AND review_status = 'pending'
            RETURNING id
        """
        values = (card_id,)
    elif action in ("publish", "unpublish"):
        query = """
            UPDATE public.cards
            SET gallery_visible = %s
            WHERE id = %s AND review_status = 'approved'
            RETURNING id
        """
        values = (action == "publish", card_id)
    else:
        abort(404)

    with psycopg.connect(
        os.environ["DATABASE_URL"], connect_timeout=10,
    ) as connection:
        updated = connection.execute(query, values).fetchone()

    if updated is None:
        abort(409, description="This action is unavailable for the card.")

    return redirect(url_for("admin_cards"), code=303)

@app.errorhandler(413)
def artwork_too_large(_error):
    return jsonify(error="The upload is too large."), 413
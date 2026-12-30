import os
import re
from io import BytesIO
import click
import psycopg
from contextlib import closing
from psycopg.rows import dict_row
from flask import Flask, abort, jsonify, render_template, request, send_file, redirect, url_for
from PIL import Image, UnidentifiedImageError
from create_card import BASE_DIR, CARD_SIZE, create_card
from threading import Lock
from uuid import uuid4
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
CARD_CREATION_ENABLED = os.environ.get("ENABLE_CARD_CREATION") == "1"
CARD_BUCKET = "card-images"
pending_preview = None
preview_lock = Lock()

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
def create_card_page():
    if not CARD_CREATION_ENABLED:
        return redirect(url_for("gallery"))

    return send_file(BASE_DIR / "create-card.html")


@app.get("/create-card.js")
def create_card_script():
    return send_file(BASE_DIR / "create-card.js")


@app.get("/style.css")
def card_styles():
    return send_file(BASE_DIR / "style.css")


@app.post("/cards/preview")
def preview_card():
    global pending_preview

    if not CARD_CREATION_ENABLED:
        abort(404)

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
    preview_id = uuid4().hex

    with preview_lock:
        pending_preview = (
            preview_id,
            (name, atk, defense, hp, flavor_text or None, spotify_url or None),
            png,
        )

    response = send_file(BytesIO(png), mimetype="image/png")
    response.headers["X-Preview-ID"] = preview_id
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
    if not CARD_CREATION_ENABLED:
        abort(404)

    preview_id = request.form.get("preview_id", "")

    with preview_lock:
        if pending_preview is None or pending_preview[0] != preview_id:
            return jsonify(error="Generate a new preview before saving."), 409

        _, card_values, png = pending_preview
        image_path = f"cards/{preview_id}.png"

        try:
            storage = card_storage()
            storage.put_object(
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
                    INSERT INTO cards
                        (name, atk, def, hp, flavor_text, spotify_url, image_path)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (image_path) DO NOTHING
                    """,
                    (*card_values, image_path),
                )
                card_id = connection.execute(
                    "SELECT id FROM cards WHERE image_path = %s",
                    (image_path,),
                ).fetchone()[0]

        except (KeyError, BotoCoreError, ClientError, psycopg.Error) as error:
            app.logger.error("Card save failed: %s", type(error).__name__)
            return jsonify(error="Could not save the card. Try again."), 500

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

@app.errorhandler(413)
def artwork_too_large(_error):
    return jsonify(error="The upload is too large."), 413
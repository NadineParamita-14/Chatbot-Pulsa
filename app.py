"""
=====================================================================
 Admin Panel API — Flask + SQLAlchemy + PyJWT
---------------------------------------------------------------------
 Sistem: Telegram Bot penjual produk digital (Pulsa)

 - Autentikasi  : JWT (PyJWT), token dikirim via header `Authorization: Bearer`
 - RBAC         : @admin_required (admin + superadmin),
                  @superadmin_required (hanya superadmin)
 - Format JSON  : { "status": "success"|"error", "data": {}, "message": "..." }

 Catatan impor:
 `my_agent/__init__.py` mengimpor `agent.py` (Google ADK + dependensi bot),
 jadi model diambil LANGSUNG dari my_agent/models.py lewat sys.path
 agar admin panel tidak ikut memuat dependensi bot Telegram/ADK.
=====================================================================
"""

import base64
import io
import json
import os
import time
import uuid

from dotenv import load_dotenv
load_dotenv()

import re
import sys
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

import jwt
import PyPDF2
import redis
import requests
from flask import Flask, g, jsonify, render_template, request
from flask_cors import CORS
from flask_socketio import SocketIO
from sqlalchemy import distinct, false, func
from sqlalchemy.orm import joinedload
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------
# Impor modul model dari my_agent/models.py
# ---------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
MY_AGENT_DIR = BASE_DIR / "my_agent"
sys.path.insert(0, str(MY_AGENT_DIR))

from models import (  # noqa: E402
    Admin,
    AdminAgentAccess,
    AdminRole,
    AgentConfig,
    AgentWahaSession,
    AiUsageLog,
    ChatHistory,
    DcbApiLog,
    Document,
    ModelAgent,
    Order,
    OrderItem,
    OrderPayment,
    Product,
    RagDocument,
    SessionLocal,
    User,
    init_db,
    CHANNEL_TELEGRAM,
    CHANNEL_WHATSAPP,
)

# Logika bisnis order (verifikasi + potong stok) dibagi pakai dengan bot
from db_service import (  # noqa: E402
    check_order_status,
    create_new_agent_config,
    create_new_order,
    ensure_cs_agent_prompt_upgrade,
    ensure_model_migration,
    ensure_toxic_rule_in_prompts,
    get_agent_config,
    get_agent_telegram_token,
    get_ai_usage_logs,
    get_dashboard_charts,
    get_dcb_api_logs,
    get_dcb_config,
    get_ai_usage_summary,
    get_all_rag_knowledge,
    get_chatted_users,
    get_chat_history as fetch_agent_chat_history,  # hindari bentrok nama route
    get_last_10_history,
    get_or_create_user,
    get_products_json_string,
    log_ai_usage,
    log_dcb_api_call,
    parse_waha_sender,
    is_agent_active,
    is_user_blocked,
    is_user_in_manual_mode,
    mark_order_as_paid,
    mark_chat_session_read,
    register_incoming_message,
    save_chat_history,
    set_user_blocked,
)

# .env di root (untuk JWT_SECRET dsb). models.py sendiri sudah memuat
# my_agent/.env (DATABASE_URL) saat diimpor.
from dotenv import load_dotenv  # noqa: E402

load_dotenv(BASE_DIR / ".env")

# Dipanggil di level modul (bukan hanya __main__) agar ikut jalan saat
# server start di mana pun — python app.py maupun gunicorn (Docker).
# Idempoten: prompt cs_agent hanya ditimpa bila belum versi Function
# Calling (DCB); lalu ATURAN MUTLAK toxic ditambahkan ke prompt yang
# belum memilikinya. Best-effort: kegagalan DB tidak boleh menggagalkan
# start aplikasi.
try:
    ensure_cs_agent_prompt_upgrade()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: ensure_cs_agent_prompt_upgrade gagal: {_e}")

try:
    ensure_model_migration()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: ensure_model_migration gagal: {_e}")

try:
    ensure_toxic_rule_in_prompts()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: ensure_toxic_rule_in_prompts gagal: {_e}")

# ---------------------------------------------------------------------
# Konfigurasi Aplikasi
# ---------------------------------------------------------------------
app = Flask(__name__)

# CORS: frontend SPA diizinkan memanggil semua endpoint /api/*
CORS(app, resources={r"/api/*": {"origins": "*"}})

# Socket.IO — notifikasi real-time pesan masuk WA/Telegram ke Admin Panel
# (suara + push notification browser + update UI Riwayat Chat).
# CATATAN async_mode: instruksi awal menyebut eventlet, tapi eventlet rapuh
# di Windows (dev) dan butuh worker khusus (`gunicorn -k eventlet`) —
# "threading" berjalan di mana-mana dan transport long-polling-nya cukup
# untuk skala admin panel. Gunicorn di Dockerfile memakai --threads agar
# polling tidak memblokir request lain.
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

JWT_SECRET = os.getenv("JWT_ADMIN_SECRET", "rahasia-dev-ganti-di-produksi")
JWT_ALGORITHM = "HS256"
# Sesi login persisten 3 hari: token bertahan 72 jam di localStorage
# sehingga admin di mobile tidak perlu login ulang setiap hari
# (pengganti PERMANENT_SESSION_LIFETIME — auth panel ini memakai JWT,
# bukan session cookie Flask).
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "72"))


# =====================================================================
# SESI DATABASE
# Satu session SQLAlchemy per request, disimpan di flask.g,
# lalu ditutup otomatis setelah request selesai (teardown).
# =====================================================================
def get_db():
    """Ambil (atau buat) session DB untuk request yang sedang berjalan."""
    if "db" not in g:
        g.db = SessionLocal()
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    """Wajib: pastikan session ditutup/rollback setiap akhir request."""
    db = g.pop("db", None)
    if db is not None:
        if exception is not None:
            db.rollback()
        db.close()


# =====================================================================
# HELPER RESPONS JSON TERSTANDAR
# =====================================================================
def ok(data=None, message="OK", code=200, meta=None):
    """Respons sukses terstandar. `meta` opsional membawa info paginasi
    (page/per_page/total/total_pages) — frontend membacanya lewat res.meta."""
    body = {"status": "success", "data": data, "message": message}
    if meta is not None:
        body["meta"] = meta
    return jsonify(body), code


def err(message="Terjadi kesalahan", code=400, data=None):
    return jsonify({"status": "error", "data": data, "message": message}), code


def api_endpoint(fn):
    """Dekorator kecil: tangkap exception -> respons error terstandar."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as e:  # kesalahan validasi input
            get_db().rollback()
            return err(str(e), 400)
        except Exception as e:  # kesalahan tak terduga
            get_db().rollback()
            return err(f"Kesalahan server: {e}", 500)

    return wrapper


# =====================================================================
# AUTENTIKASI & RBAC DECORATORS
# =====================================================================
def create_token(admin: Admin) -> str:
    """Buat JWT berisi identitas admin (kadaluarsa sesuai JWT_EXPIRE_HOURS)."""
    payload = {
        "sub": str(admin.id),
        "username": admin.username,
        "full_name": admin.full_name,
        "role": admin.role.value if isinstance(admin.role, AdminRole) else str(admin.role),
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _decode_token(header_value: str):
    """Validasi header Authorization. Kembalikan (payload, None) atau (None, pesan)."""
    if not header_value or not header_value.startswith("Bearer "):
        return None, "Token tidak ditemukan, silakan login."
    token = header_value.split(" ", 1)[1]
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM]), None
    except jwt.ExpiredSignatureError:
        return None, "Token kedaluwarsa, silakan login kembali."
    except jwt.InvalidTokenError:
        return None, "Token tidak valid."


# =====================================================================
# TOKEN BLACKLIST (untuk endpoint logout)
# JWT sifatnya stateless; agar logout benar-benar mencabut token,
# klaim (sub, exp) token yang di-logout disimpan sementara di memori.
# Cukup untuk proses tunggal (development). Untuk produksi multi-worker,
# ganti dengan penyimpanan bersama (Redis, tabel DB, dsb).
# =====================================================================
_token_blacklist: set = set()


def _blacklist_token(payload: dict) -> None:
    """Catat token sebagai dicabut sampai waktu kedaluwarsanya."""
    entry = (payload.get("sub"), int(payload.get("exp", 0)))
    _token_blacklist.add(entry)
    # Buang entri yang sudah kedaluwarsa agar set tidak tumbuh tanpa batas
    now = int(datetime.now(timezone.utc).timestamp())
    _token_blacklist.difference_update(t for t in _token_blacklist if t[1] <= now)


def _is_blacklisted(payload: dict) -> bool:
    return (payload.get("sub"), int(payload.get("exp", 0))) in _token_blacklist


def _load_current_admin(payload):
    """Ambil admin dari DB berdasarkan klaim `sub` dan pastikan aktif."""
    db = get_db()
    admin = db.get(Admin, int(payload["sub"]))
    if admin is None or not admin.is_active:
        return None
    g.current_admin = admin
    g.token_payload = payload  # dipakai endpoint logout untuk mencabut token
    return admin


def admin_required(fn):
    """Izinkan role 'admin' dan 'superadmin' (harus login & aktif)."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        payload, error = _decode_token(request.headers.get("Authorization"))
        if error:
            return err(error, 401)
        if _is_blacklisted(payload):
            return err("Token sudah di-logout, silakan login kembali.", 401)
        if _load_current_admin(payload) is None:
            return err("Akun tidak ditemukan atau sedang nonaktif.", 403)
        return fn(*args, **kwargs)

    return wrapper


def superadmin_required(fn):
    """Hanya izinkan role 'superadmin'."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        payload, error = _decode_token(request.headers.get("Authorization"))
        if error:
            return err(error, 401)
        if _is_blacklisted(payload):
            return err("Token sudah di-logout, silakan login kembali.", 401)
        admin = _load_current_admin(payload)
        if admin is None:
            return err("Akun tidak ditemukan atau sedang nonaktif.", 403)
        if admin.role != AdminRole.SUPERADMIN:
            return err("Akses ditolak: halaman ini khusus superadmin.", 403)
        return fn(*args, **kwargs)

    return wrapper


# =====================================================================
# SERIALIZER (model -> dict JSON)
# =====================================================================
def _iso(dt):
    return dt.isoformat() if dt else None


def serialize_admin(a: Admin) -> dict:
    return {
        "id": a.id,
        "username": a.username,
        "full_name": a.full_name,
        "role": a.role.value if isinstance(a.role, AdminRole) else str(a.role),
        "is_active": a.is_active,
        "created_at": _iso(a.created_at),
        "updated_at": _iso(a.updated_at),
    }


def serialize_product(p: Product) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "qty": p.qty,
        "price": float(p.price),
        "description": p.description,
        "created_at": _iso(p.created_at),
        "updated_at": _iso(p.updated_at),
    }


def serialize_order_item(i: OrderItem) -> dict:
    return {
        "id": i.id,
        "order_id": i.order_id,
        "product_id": i.product_id,
        "product_name": i.product.name if i.product else None,
        "qty": i.qty,
        "total_items": i.total_items,
    }


def serialize_order(o: Order, with_items: bool = True) -> dict:
    data = {
        "id": o.id,
        "invoice_number": o.invoice_number,
        "status": o.status,
        "sub_amount": float(o.sub_amount),
        "tax": float(o.tax),
        "total_amount": float(o.total_amount),
        "total_items": o.total_items,
        "user_id": o.user_id,
        "payment_status": o.payment.status if o.payment else None,
        "created_at": _iso(o.created_at),
        "updated_at": _iso(o.updated_at),
    }
    if with_items:
        data["items"] = [serialize_order_item(i) for i in o.items]
    return data


def serialize_chat(c: ChatHistory) -> dict:
    return {
        "id": c.id,
        "user_id": c.user_id,
        "channel": c.user.channel if c.user else None,
        "platform_id": c.user.platform_id if c.user else None,
        "user_name": c.user.full_name if c.user else None,
        "username": c.user.username if c.user else None,
        "agent_id": c.agent_id,
        "model_name": c.model_name,
        "input": c.input,
        "output": c.output,
        "created_at": _iso(c.created_at),
    }


def serialize_agent_config(cfg: AgentConfig) -> dict:
    return {
        "id": cfg.id,
        "agent_id": cfg.agent_id,
        "name": cfg.name,
        "telegram_token": cfg.telegram_token,
        "is_active": bool(cfg.is_active),
        "provider": cfg.provider,
        "model_name": cfg.model_name,
        "system_prompt": cfg.system_prompt,
        "temperature": cfg.temperature,
        # Konfigurasi DCB (pindahan dari .env) — superadmin mengaturnya
        # lewat form Agent Config; dipakai tool check-status/unsub.
        "dcb_base_url": cfg.dcb_base_url,
        "dcb_auth_username": cfg.dcb_auth_username,
        "dcb_auth_password": cfg.dcb_auth_password,
        "created_at": _iso(cfg.created_at),
        "updated_at": _iso(cfg.updated_at),
    }


# =====================================================================
# HELPER PAGINASI & VALIDASI
# =====================================================================
def paginate(query, default_per_page=10):
    """Potong query menjadi halaman (maks 10 baris/halaman secara default).
    Kembalikan (items, meta)."""
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = min(max(request.args.get("per_page", default_per_page, type=int) or default_per_page, 1), 100)
    total = query.count()
    items = query.offset((page - 1) * per_page).limit(per_page).all()
    meta = {
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": (total + per_page - 1) // per_page,
    }
    return items, meta


def parse_decimal(value, field: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Kolom '{field}' harus berupa angka.")


# =====================================================================
# ROUTE: HALAMAN SPA
# =====================================================================
@app.route("/")
def index():
    """Satu-satunya halaman HTML — seluruh UI dikelola router hash di frontend."""
    return render_template("index.html")


# =====================================================================
# ENDPOINT: AUTH
# =====================================================================
@app.route("/api/auth/login", methods=["POST"])
@api_endpoint
def login():
    db = get_db()
    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""

    if not username or not password:
        raise ValueError("Username dan password wajib diisi.")

    admin = db.query(Admin).filter_by(username=username).first()
    # Pesan error sengaja sama agar tidak membocorkan username yang terdaftar
    if admin is None or not check_password_hash(admin.password_hash, password):
        return err("Username atau password salah.", 401)
    if not admin.is_active:
        return err("Akun Anda dinonaktifkan. Hubungi superadmin.", 403)

    db.refresh(admin)  # pastikan updated_at terbaca
    return ok(
        data={"token": create_token(admin), "admin": serialize_admin(admin)},
        message="Login berhasil.",
    )


@app.route("/api/auth/me", methods=["GET"])
@admin_required
@api_endpoint
def me():
    """Profil admin yang sedang login (dipakai frontend saat refresh halaman)."""
    return ok(data=serialize_admin(g.current_admin))


@app.route("/api/auth/logout", methods=["POST"])
@admin_required
@api_endpoint
def logout():
    """Cabut token saat ini: klaim (sub, exp) dimasukkan ke blacklist
    sehingga token yang sama tidak bisa dipakai lagi meski belum kedaluwarsa."""
    _blacklist_token(g.token_payload)
    return ok(message="Logout berhasil.")


# =====================================================================
# ENDPOINT: DASHBOARD
# =====================================================================
def _dashboard_filters():
    """Parse filter global dashboard dari query string.

    Mendukung `agent_id`, `start_date`, `end_date` (format YYYY-MM-DD).
    Kembalikan (agent_id, start_dt, end_dt, error). Tanggal akhir mencakup
    sepanjang hari itu (23:59:59 UTC) agar filter inklusif."""
    agent_id = (request.args.get("agent_id") or "").strip() or None
    start_raw = (request.args.get("start_date") or "").strip()
    end_raw = (request.args.get("end_date") or "").strip()

    start_dt = end_dt = None
    try:
        if start_raw:
            start_dt = datetime.strptime(start_raw, "%Y-%m-%d").replace(
                hour=0, minute=0, second=0, tzinfo=timezone.utc
            )
        if end_raw:
            end_dt = datetime.strptime(end_raw, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
    except ValueError:
        return agent_id, None, None, "Format tanggal tidak valid (gunakan YYYY-MM-DD)."

    if start_dt and end_dt and start_dt > end_dt:
        return agent_id, None, None, "Tanggal mulai tidak boleh setelah tanggal akhir."
    return agent_id, start_dt, end_dt, None


def _resolve_agent_scope(db, requested_agent_id: str | None):
    """Terapkan RBAC pada filter agent dashboard.

    Superadmin: bebas memakai agent_id mana pun (None = semua agent).
    Admin: dipaksa ke agent penugasannya — parameter dari client diabaikan
    agar ia tidak bisa mengintip statistik agent milik admin lain.
    Kembalikan (agent_id_efektif, error)."""
    if g.current_admin.role == AdminRole.SUPERADMIN:
        return requested_agent_id, None
    assigned = _assigned_agents_for_admin(db, g.current_admin)
    if not assigned:
        return "__none__", None  # tanpa penugasan -> semua metrik nol
    return assigned[0].agent_id, None


@app.route("/api/dashboard/charts", methods=["GET"])
@admin_required
@api_endpoint
def dashboard_charts():
    """Dataset dua chart dashboard: rincian harian biaya AI per model dan
    tren pelanggan unik per hari — semua mengikuti filter
    ?agent_id=&start_date=&end_date=.

    RBAC: dataset `models` (biaya AI = data finansial) hanya dikirim ke
    superadmin — role `admin` hanya menerima tren pelanggan."""
    db = get_db()
    agent_id, start_dt, end_dt, error = _dashboard_filters()
    if error:
        return err(error, 400)
    agent_id, scope_error = _resolve_agent_scope(db, agent_id)
    if scope_error:
        return err(scope_error, 403)

    data = get_dashboard_charts(agent_id=agent_id, start_dt=start_dt, end_dt=end_dt)
    if g.current_admin.role != AdminRole.SUPERADMIN:
        data.pop("models", None)
    return ok(data=data)


@app.route("/api/dashboard/stats", methods=["GET"])
@admin_required
@api_endpoint
def dashboard_stats():
    """Statistik dashboard — fokus Customer Service.

    Semua metrik percakapan/AI/unreg mengikuti filter global
    ?agent_id=&start_date=&end_date=. Metrik status point-in-time
    (pengguna diblokir, mode manual) tetap global karena bukan data
    historis per agent/tanggal.

    RBAC: role admin selalu discope ke agent penugasannya, dan biaya AI
    bulan ini hanya dikirim ke superadmin."""
    db = get_db()
    now = datetime.now(timezone.utc)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    agent_id, start_dt, end_dt, error = _dashboard_filters()
    if error:
        return err(error, 400)
    agent_id, scope_error = _resolve_agent_scope(db, agent_id)
    if scope_error:
        return err(scope_error, 403)

    # Filter bersama tabel chat: agent + rentang tanggal (bila diisi).
    def chat_scope(query):
        if agent_id == "__none__":
            return query.filter(false())
        if agent_id:
            query = query.filter(ChatHistory.agent_id == agent_id)
        if start_dt:
            query = query.filter(ChatHistory.created_at >= start_dt)
        if end_dt:
            query = query.filter(ChatHistory.created_at <= end_dt)
        return query

    # Kartu "Chat Hari Ini": dengan rentang filter -> hitungan dalam rentang;
    # tanpa rentang -> perilaku lama (chat sejak awal hari ini).
    if start_dt or end_dt:
        chats_today_val = chat_scope(db.query(func.count(ChatHistory.id))).scalar() or 0
    else:
        chats_today_val = (
            chat_scope(
                db.query(func.count(ChatHistory.id)).filter(
                    ChatHistory.created_at >= start_of_day
                )
            ).scalar()
            or 0
        )

    def ai_scope(query, default_start):
        if agent_id == "__none__":
            return query.filter(false())
        if agent_id:
            query = query.filter(AiUsageLog.agent_id == agent_id)
        query = query.filter(AiUsageLog.created_at >= (start_dt or default_start))
        if end_dt:
            query = query.filter(AiUsageLog.created_at <= end_dt)
        return query

    def unreg_scope(query):
        if agent_id == "__none__":
            return query.filter(false())
        if agent_id:
            query = query.filter(DcbApiLog.agent_id == agent_id)
        if start_dt:
            query = query.filter(DcbApiLog.created_at >= start_dt)
        if end_dt:
            query = query.filter(DcbApiLog.created_at <= end_dt)
        return query

    stats = {
        # --- Aktivitas percakapan (terfilter agent + rentang) ---
        # Pelanggan unik yang pernah chat dalam cakupan filter
        "total_customers": (
            chat_scope(
                db.query(func.count(distinct(User.platform_id)))
                .select_from(ChatHistory)
                .join(User, User.id == ChatHistory.user_id)
            ).scalar()
            or 0
        ),
        "total_chats": chat_scope(db.query(func.count(ChatHistory.id))).scalar() or 0,
        # Dengan rentang filter = hitungan rentang; tanpa = hari ini
        "chats_today": chats_today_val,
        # --- Pemakaian AI (sumber: ai_usage_logs) ---
        "ai_replies_today": (
            ai_scope(db.query(func.count(AiUsageLog.id)), start_of_day).scalar() or 0
        ),
        "ai_cost_month": float(
            ai_scope(
                db.query(func.coalesce(func.sum(AiUsageLog.total_cost), 0)),
                start_of_month,
            ).scalar()
            or 0
        ),
        # --- Hasil unreg DCB (sumber: audit dcb_api_logs) ---
        "unreg_success": (
            unreg_scope(
                db.query(func.count(DcbApiLog.id)).filter(
                    DcbApiLog.tool_name == "unsubscribe_service",
                    DcbApiLog.success.is_(True),
                )
            ).scalar()
            or 0
        ),
        # --- Moderasi / human takeover (status kini — global) ---
        "blocked_users": (
            db.query(func.count(User.id)).filter(User.is_blocked.is_(True)).scalar() or 0
        ),
        "manual_mode_users": (
            db.query(func.count(User.id))
            .filter(User.is_manual_mode.is_(True))
            .scalar()
            or 0
        ),
    }

    # 5 aktivitas chat terbaru untuk tabel ringkasan dashboard (terfilter)
    recent = chat_scope(
        db.query(ChatHistory).options(joinedload(ChatHistory.user))
    ).order_by(ChatHistory.created_at.desc()).limit(5).all()
    stats["recent_chats"] = [
        {
            "full_name": (c.user.full_name if c.user else None) or "Tidak dikenal",
            "platform_id": c.user.platform_id if c.user else "-",
            # Nomor WA asli hasil resolve LID (kolom username) — agar tabel
            # dashboard menampilkan kontak rapi, bukan LID internal.
            "username": c.user.username if c.user else None,
            "channel": c.user.channel if c.user else "-",
            "agent_id": c.agent_id,
            "input": (c.input or "")[:100],
            "created_at": _iso(c.created_at),
        }
        for c in recent
    ]

    # RBAC: biaya AI bulan ini = data finansial, hanya untuk superadmin.
    if g.current_admin.role != AdminRole.SUPERADMIN:
        stats.pop("ai_cost_month", None)

    return ok(data=stats)


# =====================================================================
# ENDPOINT: PRODUCTS (CRUD — tulis hanya superadmin)
# =====================================================================
@app.route("/api/products", methods=["GET"])
@admin_required
@api_endpoint
def list_products():
    db = get_db()
    products = db.query(Product).order_by(Product.created_at.desc()).all()
    return ok(data=[serialize_product(p) for p in products])


def _product_from_payload(data, product: Product) -> Product:
    """Validasi & terapkan payload produk ke objek Product."""
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("Nama produk wajib diisi.")
    if len(name) > 150:
        raise ValueError("Nama produk maksimal 150 karakter.")

    try:
        qty = int(data.get("qty", 0))
    except (TypeError, ValueError):
        raise ValueError("Stok (qty) harus berupa bilangan bulat.")
    if qty < 0:
        raise ValueError("Stok (qty) tidak boleh negatif.")

    price = parse_decimal(data.get("price"), "price")
    if price < 0:
        raise ValueError("Harga tidak boleh negatif.")

    product.name = name
    product.qty = qty
    product.price = price
    product.description = (data.get("description") or "").strip() or None
    return product


@app.route("/api/products", methods=["POST"])
@superadmin_required
@api_endpoint
def create_product():
    db = get_db()
    body = request.get_json(silent=True) or {}
    product = _product_from_payload(body, Product())
    db.add(product)
    db.commit()
    return ok(data=serialize_product(product), message="Produk berhasil ditambahkan.", code=201)


@app.route("/api/products/<int:product_id>", methods=["PUT"])
@superadmin_required
@api_endpoint
def update_product(product_id: int):
    db = get_db()
    product = db.get(Product, product_id)
    if product is None:
        return err("Produk tidak ditemukan.", 404)
    body = request.get_json(silent=True) or {}
    _product_from_payload(body, product)
    db.commit()
    return ok(data=serialize_product(product), message="Produk berhasil diperbarui.")


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
@superadmin_required
@api_endpoint
def delete_product(product_id: int):
    db = get_db()
    product = db.get(Product, product_id)
    if product is None:
        return err("Produk tidak ditemukan.", 404)

    # orders_items.product_id memakai ondelete="RESTRICT" -> cek dulu
    used = db.query(OrderItem).filter_by(product_id=product_id).first()
    if used is not None:
        return err("Produk tidak dapat dihapus karena sudah digunakan dalam pesanan.", 400)

    db.delete(product)
    db.commit()
    return ok(message="Produk berhasil dihapus.")


# =====================================================================
# ENDPOINT: ORDERS (read + verifikasi pembayaran)
# =====================================================================
@app.route("/api/orders", methods=["GET"])
@admin_required
@api_endpoint
def list_orders():
    db = get_db()
    query = db.query(Order).options(
        joinedload(Order.payment),
        joinedload(Order.items).joinedload(OrderItem.product),
    )

    status = (request.args.get("status") or "").strip().lower()
    if status in ("pending", "success", "failed"):
        query = query.filter(Order.status == status)

    # Pencarian nomor invoice (parsel, tidak peka huruf besar/kecil)
    search = (request.args.get("search") or "").strip()
    if search:
        query = query.filter(Order.invoice_number.ilike(f"%{search}%"))

    query = query.order_by(Order.created_at.desc())
    orders, meta = paginate(query, default_per_page=20)
    return ok(data={"items": [serialize_order(o) for o in orders], "meta": meta})


@app.route("/api/orders/<int:order_id>", methods=["GET"])
@admin_required
@api_endpoint
def get_order(order_id: int):
    db = get_db()
    order = (
        db.query(Order)
        .options(joinedload(Order.payment), joinedload(Order.items).joinedload(OrderItem.product))
        .filter(Order.id == order_id)
        .first()
    )
    if order is None:
        return err("Pesanan tidak ditemukan.", 404)
    return ok(data=serialize_order(order))


@app.route("/api/orders/<int:order_id>/verify-payment", methods=["PATCH"])
@admin_required
@api_endpoint
def verify_payment(order_id: int):
    """Set pembayaran jadi 'paid', status order jadi 'success', dan potong
    stok produk — delegasi ke mark_order_as_paid agar logikanya identik
    dengan alur verifikasi lewat bot (stok hanya terpotong sekali)."""
    db = get_db()
    order = db.get(Order, order_id)
    if order is None:
        return err("Pesanan tidak ditemukan.", 404)

    result = mark_order_as_paid(order.invoice_number)
    if result.get("status") != "success":
        # status 'info' berarti order sudah 'success' sebelumnya -> 409 Conflict
        code = 409 if result.get("status") == "info" else 400
        return err(result.get("message", "Verifikasi pembayaran gagal."), code)

    # Ambil ulang data terbaru: status & stok sudah berubah di DB lewat
    # session lain (mark_order_as_paid memakai SessionLocal sendiri).
    db.expire_all()
    order = (
        db.query(Order)
        .options(joinedload(Order.payment), joinedload(Order.items).joinedload(OrderItem.product))
        .filter(Order.id == order_id)
        .first()
    )
    return ok(
        data=serialize_order(order),
        message=result.get("message", "Pembayaran diverifikasi & stok dikurangi."),
    )


# Agent pemilik bot transaksi: sumber token Telegram untuk notifikasi
# pembayaran & balasan manual admin (pesanan dibuat oleh bot penjualan).
# Token diambil dari DATABASE — sama seperti bot.py — bukan dari .env.
NOTIFY_AGENT_ID = "pulsa_agent"


def _notify_buyer(invoice_number: str) -> dict:
    """Kirim pesan 'pembayaran terverifikasi' ke pemilik invoice sesuai
    channel-nya (Telegram via bot agent penjualan, WhatsApp via WAHA).
    Bersifat best-effort: selalu mengembalikan {"sent": bool, "detail": str}
    dan TIDAK melempar exception — kegagalan kirim tidak boleh menggagalkan
    webhook karena pembayaran sendiri sudah tercatat di database.
    """
    db = get_db()
    order = db.query(Order).filter_by(invoice_number=invoice_number).first()
    if order is None or order.user_id is None:
        return {"sent": False, "detail": "Order tidak memiliki pemilik (user_id) — notifikasi dilewati."}

    user = order.user
    if user is None:
        return {"sent": False, "detail": "User pemilik order tidak ditemukan — notifikasi dilewati."}

    text = (
        f"✅ *Pembayaran untuk invoice {invoice_number} telah berhasil "
        f"diverifikasi. Pesanan Anda sedang diproses!*"
    )

    # WhatsApp: kirim lewat sesi WAHA (identitas user WA tak butuh token bot)
    if user.channel == CHANNEL_WHATSAPP:
        if _send_waha_text(_waha_chat_id(user), text):
            return {"sent": True, "detail": "Notifikasi WhatsApp (WAHA) terkirim."}
        return {
            "sent": False,
            "detail": "Gagal mengirim notifikasi WAHA — periksa WAHA_BASE_URL/WHATSAPP_SESSION.",
        }

    # Telegram: token bot diambil dari tabel agent_configs (pulsa_agent)
    bot_token = get_agent_telegram_token(NOTIFY_AGENT_ID)
    if not bot_token:
        print(f"[NOTIF] Token Telegram '{NOTIFY_AGENT_ID}' belum diisi di Admin Panel — notifikasi dilewati.")
        return {
            "sent": False,
            "detail": f"Token Telegram '{NOTIFY_AGENT_ID}' belum diisi di Admin Panel — notifikasi dilewati.",
        }
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": user.platform_id, "text": text, "parse_mode": "Markdown"},
            timeout=15,
        )
        result = resp.json()
        if result.get("ok"):
            return {"sent": True, "detail": "Notifikasi Telegram terkirim."}
        return {"sent": False, "detail": f"Telegram menolak pesan: {result.get('description', 'tidak diketahui')}"}
    except requests.RequestException as e:
        return {"sent": False, "detail": f"Gagal menghubungi Telegram: {e}"}


# =====================================================================
# ENDPOINT: PAYMENT WEBHOOK — callback dari Payment Gateway (simulasi)
# Sengaja TANPA @admin_required: pemanggilnya adalah gateway, bukan admin.
# Autentikasi dilakukan lewat `secret_key` di dalam payload JSON.
# =====================================================================
PAYMENT_CALLBACK_SECRET = os.getenv("PAYMENT_CALLBACK_SECRET", "my_secret_key_123")


@app.route("/api/payments/callback", methods=["POST"])
def payment_callback():
    """Terima konfirmasi pembayaran dari Payment Gateway.

    Payload yang diharapkan:
        {"invoice_number": "INV-XXXXXXX", "status": "success",
         "secret_key": "my_secret_key_123"}

    - secret_key salah / tidak ada -> 403 Forbidden
    - JSON rusak / bukan object    -> 400 Bad Request
    - status == 'success'          -> mark_order_as_paid (stok ikut dipotong)
    - status lain                  -> DB tidak diubah, tetap 200
                                      (ACK agar gateway berhenti mengulang)
    """
    try:
        # silent=True: JSON rusak menghasilkan None (bukan exception),
        # sehingga balasan tetap berbentuk JSON yang rapi.
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return err("Format JSON tidak valid.", 400)

        secret_key = payload.get("secret_key") or ""
        invoice_number = (payload.get("invoice_number") or "").strip()
        status = (payload.get("status") or "").strip().lower()

        # 1. Validasi keamanan: secret_key harus persis sama
        if secret_key != PAYMENT_CALLBACK_SECRET:
            return err("Forbidden: secret_key tidak valid.", 403)

        if not invoice_number:
            return err("Field 'invoice_number' wajib diisi.", 400)

        # 2. Hanya status 'success' yang memicu pembaruan order + potong stok
        if status == "success":
            result = mark_order_as_paid(invoice_number)
            processed = result.get("status") in ("success", "info")

            # 2b. Notifikasi Telegram ke pembeli — HANYA saat verifikasi baru.
            # status 'info' = callback duplikat (order sudah sukses): jangan
            # kirim ulang pesan agar user tidak spam.
            notification = None
            if result.get("status") == "success":
                notification = _notify_buyer(invoice_number)

            return ok(
                data={
                    "invoice_number": invoice_number,
                    "processed": processed,
                    "order_status": result.get("order_status"),
                    "payment_status": result.get("payment_status"),
                    "notification": notification,
                },
                message=result.get("message", "Callback pembayaran diproses."),
            )

        # 3. Status lain: cukup terima kabar, jangan sentuh database
        return ok(
            data={
                "invoice_number": invoice_number,
                "status": status or None,
                "processed": False,
            },
            message=f"Callback diterima: status '{status or '-'}' tidak memicu pembaruan pesanan.",
        )
    except Exception as e:
        return err(f"Kesalahan server: {e}", 500)


# =====================================================================
# ENDPOINT: CHATS (read-only)
# =====================================================================
@app.route("/api/chats", methods=["GET"])
@admin_required
@api_endpoint
def list_chats():
    db = get_db()
    query = db.query(ChatHistory).options(joinedload(ChatHistory.user))

    user_id = request.args.get("user_id", type=int)
    if user_id:
        query = query.filter(ChatHistory.user_id == user_id)

    query = query.order_by(ChatHistory.created_at.desc())
    chats, meta = paginate(query, default_per_page=20)
    return ok(data={"items": [serialize_chat(c) for c in chats], "meta": meta})


# =====================================================================
# ENDPOINT: CHATS — tampilan WhatsApp-like (daftar kontak + percakapan)
# =====================================================================
@app.route("/api/chats/users", methods=["GET"])
@admin_required
@api_endpoint
def list_chat_users():
    """Daftar pengguna unik yang pernah chat dengan bot.
    Diurutkan dari pesan terakhir (terbaru di atas) untuk kontak list.
    """
    db = get_db()
    rows = (
        db.query(
            ChatHistory.user_id,
            User.channel,
            User.platform_id,
            User.telegram_id,
            User.full_name,
            User.username,
            User.is_manual_mode,
            func.max(ChatHistory.created_at).label("last_message_at"),
            func.count(ChatHistory.id).label("total_messages"),
        )
        .join(User, User.id == ChatHistory.user_id)
        .group_by(
            ChatHistory.user_id,
            User.channel,
            User.platform_id,
            User.telegram_id,
            User.full_name,
            User.username,
            User.is_manual_mode,
        )
        .order_by(func.max(ChatHistory.created_at).desc())
        .all()
    )
    return ok(
        data=[
            {
                "user_id": r.user_id,
                "channel": r.channel,
                "platform_id": r.platform_id,
                "telegram_id": r.telegram_id,
                "full_name": r.full_name,
                "username": r.username,
                "is_manual_mode": bool(r.is_manual_mode),
                "total_messages": r.total_messages,
                "last_message_at": _iso(r.last_message_at),
            }
            for r in rows
        ]
    )


@app.route("/api/chats/users/<agent_id>", methods=["GET"])
@admin_required
@api_endpoint
def list_chat_users_by_agent(agent_id: str):
    """Daftar pengguna unik yang pernah chat dengan SATU agent —
    view dua tahap Admin Panel (pilih agent -> pilih kontak).

    Mendukung filter channel (?channel=whatsapp|telegram) dan paginasi
    (?page=N, 10 kontak/halaman) — meta dikirim lewat res.meta."""
    channel = (request.args.get("channel") or "").strip().lower() or None
    if channel not in (None, CHANNEL_WHATSAPP, CHANNEL_TELEGRAM):
        return err(f"Channel '{channel}' tidak dikenal.", 400)
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    users, meta = get_chatted_users(agent_id, channel=channel, page=page, per_page=10)
    return ok(data=users, meta=meta)


@app.route("/api/chats/<int:user_id>", methods=["GET"])
@admin_required
@api_endpoint
def get_user_chat_history(user_id: int):
    """Seluruh riwayat chat satu pengguna lintas agent, kronologis."""
    db = get_db()
    user = db.get(User, user_id)
    if user is None:
        return err("Pengguna tidak ditemukan.", 404)
    chats = (
        db.query(ChatHistory)
        .options(joinedload(ChatHistory.user))
        .filter(ChatHistory.user_id == user_id)
        .order_by(ChatHistory.created_at.asc(), ChatHistory.id.asc())
        .all()
    )
    if not chats:
        return err("Tidak ada riwayat chat untuk pengguna tersebut.", 404)
    return ok(
        data={
            "user_id": user_id,
            "channel": user.channel,
            "platform_id": user.platform_id,
            "telegram_id": user.telegram_id,
            "full_name": user.full_name,
            "username": user.username,
            "is_manual_mode": bool(user.is_manual_mode),
            "messages": [
                {
                    "id": c.id,
                    "model_name": c.model_name,
                    "input": c.input,
                    "output": c.output,
                    "created_at": _iso(c.created_at),
                }
                for c in chats
            ],
        }
    )


@app.route("/api/chats/<agent_id>/<int:user_id>", methods=["GET"])
@admin_required
@api_endpoint
def get_agent_user_chat(agent_id: str, user_id: int):
    """Riwayat chat SATU user dengan SATU agent (kronologis).
    404 bila kombinasi user/agent tidak memiliki riwayat."""
    data = fetch_agent_chat_history(user_id, agent_id)
    if data is None:
        return err("Tidak ada riwayat chat untuk kombinasi pengguna & agent tersebut.", 404)
    return ok(data=data)


@app.route("/api/chats/<int:user_id>/toggle-mode", methods=["POST"])
@admin_required
@api_endpoint
def toggle_manual_mode(user_id: int):
    """Human Takeover: bolak-balikkan is_manual_mode milik user.
    True = AI dinonaktifkan untuk user tsb, admin membalas manual.
    """
    db = get_db()
    user = db.get(User, user_id)
    if user is None:
        return err("Pengguna tidak ditemukan.", 404)

    user.is_manual_mode = not user.is_manual_mode
    db.commit()
    status_txt = "diaktifkan — AI berhenti membalas" if user.is_manual_mode else "dinonaktifkan — AI kembali menangani"
    return ok(
        data={"user_id": user.id, "is_manual_mode": user.is_manual_mode},
        message=f"Manual Mode {status_txt}.",
    )


@app.route("/api/sessions/<int:session_id>/mark_read", methods=["POST"])
@admin_required
@api_endpoint
def mark_session_read(session_id: int):
    """Tandai percakapan sudah dibaca admin: reset unread_count -> 0.

    Dipanggil Admin Panel saat admin membuka chat dari sidebar (badge
    belum-dibaca dihapus di UI lalu hitungan di DB direset di belakang
    layar). Balasan AI/admin tidak pernah menaikkan hitungan ini, jadi
    reset di sini aman dilakukan berulang.
    """
    found = mark_chat_session_read(session_id)
    if not found:
        return err("Sesi percakapan tidak ditemukan.", 404)
    return ok(
        data={"session_id": session_id, "unread_count": 0},
        message="Percakapan ditandai sudah dibaca.",
    )


def _send_manual_reply(db, user: User, agent_id: str, message: str):
    """Kirim balasan manual admin ke user sesuai channel-nya (Telegram via
    bot milik agent; WhatsApp via sesi WAHA), lalu catat ke chat_histories
    (model_name='Human/Admin', input='[Admin Reply]').

    Untuk Telegram, token diambil dari agent_configs milik agent_id — tiap
    agent mengirim dari identitas botnya sendiri. Melempar ValueError untuk
    validasi gagal; mengembalikan respons Flask (ok/err).
    """
    if user.channel == CHANNEL_WHATSAPP:
        # Kirim dari perangkat milik agent ini bila ada sesi terdaftar;
        # agent tanpa perangkat WAHA memakai sesi default (WAHA_SESSION).
        if not _send_waha_text(_waha_chat_id(user), message,
                               session=_agent_waha_session(agent_id)):
            return err("Gagal mengirim pesan via WAHA — periksa konfigurasi WAHA.", 502)
    else:
        bot_token = get_agent_telegram_token(agent_id)
        if not bot_token:
            raise ValueError(
                f"Token Telegram '{agent_id}' belum diisi di Admin Panel (Agent Config)."
            )
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": user.platform_id, "text": message},
                timeout=15,
            )
            result = resp.json()
        except requests.RequestException as e:
            return err(f"Gagal menghubungi Telegram: {e}", 502)
        if not (result or {}).get("ok"):
            desc = (result or {}).get("description", "tidak diketahui")
            return err(f"Telegram menolak pesan: {desc}", 502)

    # Simpan riwayat, tercatat atas agent yang balasannya dikirim
    chat = ChatHistory(
        user_id=user.id,
        agent_id=agent_id,
        model_name="Human/Admin",
        input="[Admin Reply]",
        output=message,
    )
    db.add(chat)
    db.commit()

    return ok(
        data={
            "id": chat.id,
            "user_id": user.id,
            "agent_id": agent_id,
            "model_name": "Human/Admin",
            "input": "[Admin Reply]",
            "output": message,
            "created_at": _iso(chat.created_at),
        },
        message="Pesan berhasil dikirim ke pengguna.",
    )


@app.route("/api/chats/reply", methods=["POST"])
@admin_required
@api_endpoint
def reply_chat():
    """Balasan manual per-agent — payload WAJIB memuat agent_id & user_id.

    Payload: {"user_id": 1, "agent_id": "...", "message": "..."}
    Pesan dikirim sesuai channel user: Telegram memakai bot milik agent_id
    (token dari database), WhatsApp memakai sesi WAHA.
    """
    db = get_db()
    body = request.get_json(silent=True) or {}
    # Alias lama "telegram_id" tetap diterima demi kompatibilitas
    user_id = body.get("user_id") or body.get("telegram_id")
    agent_id = (body.get("agent_id") or "").strip()
    message = (body.get("message") or "").strip()

    if not user_id or not agent_id:
        raise ValueError("Field 'user_id' dan 'agent_id' wajib diisi.")
    if not message:
        raise ValueError("Pesan tidak boleh kosong.")

    user = db.get(User, int(user_id))
    if user is None:
        return err("Pengguna tidak ditemukan.", 404)

    return _send_manual_reply(db, user, agent_id, message)


# =====================================================================
# TELEGRAM WEBHOOK (arsitektur webhook terpusat via Flask)
# Telegram mengirim update ke /webhook/<agent_id>. URL publik diambil
# dari env PUBLIC_BASE_URL (domain produksi).
# =====================================================================
PUBLIC_BASE_URL = os.getenv(
    "PUBLIC_BASE_URL",
    "https://intern.exmp.fun",
).rstrip("/")

# ---------------------------------------------------------------------
# KONFIGURASI WAHA (WhatsApp HTTP API) — jalur keluar pesan WhatsApp.
# Webhook masuk  : /webhook/whatsapp (WAHA mengirim update ke sini).
# Kirim balasan  : POST {WAHA_BASE_URL}/api/sendText & /api/sendFile
#                  atas nama sesi WAHA_SESSION.
# ---------------------------------------------------------------------
WAHA_BASE_URL = os.getenv("WAHA_BASE_URL", "http://localhost:3000").rstrip("/")
# Sesi default (hanya fallback pengiriman: notifikasi pembayaran & balasan
# legacy). Balasan AI webhook TIDAK memakai ini — ia memakai sesi asal
# pesan masuk (lihat /webhook/whatsapp).
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
WAHA_API_KEY = os.getenv("WAHA_API_KEY") or None

# Bootstrap saja (BUKAN routing): dipakai ensure_default_waha_session_mapping()
# untuk memetakan sesi default di atas ke agent ini saat aplikasi start, agar
# setup lama yang sudah jalan tetap hidup tanpa konfigurasi ulang. Routing
# pesan WhatsApp kini murni dari tabel agent_waha_sessions.
WHATSAPP_AGENT_ID = os.getenv("WHATSAPP_AGENT_ID", "cs_agent")


# Pesan offline saat agent dimatikan (identik dengan OFFLINE_MESSAGE bot)
WEBHOOK_OFFLINE_MESSAGE = (
    "Mohon maaf, layanan sedang offline saat ini. "
    "Silakan hubungi kami kembali nanti."
)

# Folder gambar lokal yang bisa dikirim bot ke pengguna (via sendPhoto).
# LLM hanya "menyebut" nama file lewat tag [GAMBAR: x] — Flask yang
# benar-benar mengirimkan filenya (lihat _send_agent_reply / Postman).
BOT_IMAGES_DIR = BASE_DIR / "static" / "bot_images"

# Whitelist pola nama gambar — defensif terhadap path traversal:
# LLM tidak akan pernah bisa menyuruh Flask mengirim file di luar folder ini.
SAFE_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+\.(jpg|jpeg|png)$", re.IGNORECASE)
IMAGE_TAG_RE = re.compile(r"\[GAMBAR:\s*(.+?)\]")

# Aturan tag gambar — diinjeksi ke system instruction Gemini.
# (Sinkron dengan IMAGE_RULES di my_agent/agent.py)
IMAGE_RULES = """
ATURAN UTAMA PENGIRIMAN GAMBAR DAN PROMO:
1. Jika pengguna meminta brosur, daftar harga, katalog, atau gambar produk/promo, JANGAN PERNAH mengeluarkan kalimat penolakan seperti "saya tidak memiliki informasi promo" jika file gambarnya tersedia.
2. Jika maksud pengguna mengarah ke permintaan visual/brosur/daftar harga, kamu WAJIB menyertakan tag khusus di akhir baris balasan dengan format persis seperti ini: [GAMBAR: nama_file.jpg] (contoh: [GAMBAR: promo_pulsa.jpg] atau [GAMBAR: daftar_harga.jpg]).
3. Sesuaikan nama file gambar dengan yang tersedia di sistem:
   - Untuk promo / diskon / brosur umum gunakan: [GAMBAR: promo_pulsa.jpg]
   - Untuk daftar harga / produk / operator gunakan: [GAMBAR: daftar_harga.jpg]
4. Buat teks penjelasan yang ramah, singkat, dan mendukung gambar tersebut (misalnya: "Silakan cek brosur promo terbaru kami di bawah ini ya, Kak!"), tanpa kontradiksi atau menolak permintaan pengguna.
"""

# Aturan pendamping prompt — port dari bot.py (pulsa) & bot_cs.py (CS)
PULSA_PRODUCT_RULES = """
ATURAN WAJIB TERKAIT PRODUK:
1. Cocokkan pertanyaan pengguna HANYA dengan elemen array pada DAFTAR PRODUK RESMI di atas.
2. JIKA PRODUK TERSEDIA DI ARRAY:
   - Jelaskan nama produk, nominal harga resmi (Rp), sisa stok, dan deskripsinya secara ramah dan ringkas.
   - Jika 'stock' bernilai 0, beritahu bahwa produk tersebut ada di katalog tetapi saat ini STOK SEDANG HABIS.
3. JIKA PRODUK TIDAK TERDAFTAR DI ARRAY:
   - Tegaskan secara sopan bahwa produk/nominal/provider tersebut TIDAK TERSEDIA di toko saat ini.
   - DILARANG mengarang harga atau mengonfirmasi ketersediaan produk di luar array di atas.
4. JIKA PENGGUNA INGIN MEMESAN/MEMBELI:
   - Segera panggil tool `create_order_for_user` dengan mencantumkan nama produk dan jumlah (qty).
   - Setelah invoice terbuat, sampaikan rincian nomor invoice, total bayar, dan instruksi pembayarannya ke pengguna.
5. ATURAN STOK REAL-TIME (SANGAT PENTING):
   - WAJIB ABAIKAN sisa stok yang pernah kamu sebutkan di riwayat chat sebelumnya.
   - HANYA gunakan angka 'stock' yang tertera pada DAFTAR PRODUK RESMI (ARRAY DATA) TERKINI di atas untuk menjawab ketersediaan detik ini juga.
"""

CS_SERVICE_RULES = """
ATURAN WAJIB CUSTOMER SERVICE:
1. Jawab FAQ HANYA berdasarkan INFORMASI TAMBAHAN di atas. DILARANG mengarang harga atau kebijakan.
2. JIKA PENGGUNA MENANYAKAN STATUS PESANAN:
   - Minta nomor invoice bila belum ada (format: INV-XXXXXXXX).
   - Setelah nomor didapat, panggil tool `check_order_status` dengan invoice tersebut.
   - Sampaikan hasil apa adanya (status pesanan & pembayaran) dengan ramah.
3. Jika pembayaran sudah 'paid' tapi pesanan belum 'success', jelaskan bahwa pesanan sedang
   dalam proses verifikasi dan akan segera diproses.
4. Jika keluhan tidak bisa diselesaikan otomatis, beri tahu bahwa admin manusia akan segera
   mengambil alih percakapan untuk membantu.
5. Bot ini TIDAK membuat pesanan baru. Untuk pembelian, arahkan pengguna ke bot penjualan.
"""

_gemini_client = None


def _get_gemini_client():
    """Singleton client Gemini (lazy: SDK baru dimuat saat webhook dipakai)."""
    global _gemini_client
    if _gemini_client is None:
        from google import genai
        _gemini_client = genai.Client(
            api_key=os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        )
    return _gemini_client


# ---------------------------------------------------------------------
# TOOLS DCB (Direct Carrier Billing) — CS Agent PT Pass Indonesia.
# Docstring di bawah DIBACA Gemini untuk memutuskan kapan tool dipanggil
# — jangan diubah sembarangan.
# ---------------------------------------------------------------------
def _normalize_msisdn(raw) -> str | None:
    """Normalisasi nomor HP ke format MSISDN 62xxxxxxxxxx (v10/v11).

    Buang semua non-digit (spasi, strip, tanda '+'), lalu awalan 0 -> 62
    (contoh: '0812...' -> '62812...'). Return None bila hasil tidak cocok
    pola 62\\d{8,13} — dipakai sebagai sinyal 'nomor tidak valid' agar
    pemanggil bisa meminta nomor yang benar alih-alih menyentuh API DCB.
    """
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    return digits if re.fullmatch(r"62\d{8,13}", digits) else None


# Konteks audit DCB: _process_agent_message memasang identitas pemicu
# (agent + pelanggan) sebelum LLM dipanggil; _dcb_post membacanya saat
# menulis baris audit. ContextVar aman utk request konkuren (bukan
# global biasa yang bisa tertukar antar-thread).
_dcb_audit_ctx: ContextVar = ContextVar("dcb_audit_ctx", default=None)


def _dcb_post(tool_name: str, path: str, payload: dict, timeout: int = 10):
    """SATU-SATUNYA pintu hit HTTP ke API DCB + audit log otomatis.

    Semua panggilan check-status/unsub WAJIB lewat sini agar setiap hit
    tercatat di tabel dcb_api_logs: payload persis yang dikirim, status &
    isi respons mentah, durasi, dan konteks pelanggan pemicunya (dari
    _dcb_audit_ctx). Konfigurasi koneksi (base URL + kredensial basic
    auth) dibaca dari kolom dcb_* tabel agent_configs milik agent
    pemicu — BUKAN lagi dari .env. Return (response, error): error None
    bila HTTP selesai (status apa pun — termasuk 4xx/5xx, itu bukan
    error koneksi); string pesan bila konfigurasi tak lengkap atau
    request gagal total (timeout/koneksi) dan response berupa None.
    """
    ctx = _dcb_audit_ctx.get() or {}

    # Konfigurasi dari database (kolom dcb_* agent_configs). Tolak dengan
    # pesan jelas bila belum diisi superadmin — JANGAN diam-diam memakai
    # default env lagi.
    dcb = get_dcb_config(ctx.get("agent_id") or "cs_agent")
    if not dcb["base_url"] or not dcb["username"] or not dcb["password"]:
        return None, (
            "Konfigurasi API DCB belum lengkap. Lengkapi kolom dcb_base_url, "
            f"dcb_auth_username, dan dcb_auth_password untuk agent "
            f"'{ctx.get('agent_id') or 'cs_agent'}' di Admin Panel."
        )
    url = f"{dcb['base_url'].rstrip('/')}{path}"

    started = time.perf_counter()
    try:
        # Basic Auth dari database (nilai Postman collection lama kini di
        # kolom agent). Tanpa ini server menjawab 401.
        response = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            auth=(dcb["username"], dcb["password"]),
            timeout=timeout,
        )
    except Exception as e:
        duration_ms = int((time.perf_counter() - started) * 1000)
        log_dcb_api_call(
            tool_name=tool_name, endpoint=url, request_payload=payload,
            http_status=None, response_body=None, duration_ms=duration_ms,
            success=False, error_message=str(e),
            agent_id=ctx.get("agent_id"), platform_id=ctx.get("platform_id"),
            channel=ctx.get("channel"),
        )
        return None, str(e)

    duration_ms = int((time.perf_counter() - started) * 1000)
    log_dcb_api_call(
        tool_name=tool_name, endpoint=url, request_payload=payload,
        http_status=response.status_code, response_body=response.text,
        duration_ms=duration_ms, success=(response.status_code == 200),
        agent_id=ctx.get("agent_id"), platform_id=ctx.get("platform_id"),
        channel=ctx.get("channel"),
    )
    return response, None


def check_subscription_status(pin: str, code: str) -> dict:
    """
    Mengecek status aktif/inaktif dari layanan berlangganan pelanggan ke sistem DCB.
    Gunakan tool ini HANYA SETELAH berhasil mengekstrak 'pin' dan 'code' dari SMS pelanggan.
    Nomor HP TIDAK diperlukan — sistem DCB mengenali langganan dari PIN & kode layanan.

    CRITICAL WARNING: DO NOT call this tool when the user first sends the SMS
    proof (Stage 1). ONLY call this tool IF the user has explicitly stated that
    manual unreg failed AND you are at Stage 2 or Stage 3.

    Args:
        pin: PIN verifikasi (boleh alfanumerik, misal: GbOwV9KA) yang diekstrak dari pesan/SMS pelanggan.
        code: Kode layanan resmi (misal: HISTERIA, GOFIT3).
    """
    payload = {
        "pin": pin,
        "code": code
    }

    # Hit HTTP + audit log lewat pintu tunggal _dcb_post — base URL &
    # kredensial dibaca dari kolom dcb_* agent_configs di sana.
    response, conn_err = _dcb_post(
        "check_subscription_status", "/api/v1/check-status", payload)
    if conn_err is not None:
        return {"status": "error", "message": f"Gagal terhubung ke server DCB: {conn_err}"}

    status_code = response.status_code
    if status_code == 200:
        data = response.json()
        return {
            "status": "success",
            "is_active": data.get("data", {}).get("is_active"),
            "service_code": data.get("data", {}).get("service_code"),
            "message": f"Layanan berstatus {data.get('message')}"
        }
    elif status_code == 400:
        try:
            error_data = response.json()
            if isinstance(error_data, list) and len(error_data) > 0:
                missing_field = error_data[0].get("FailedField", "Unknown")
                return {"status": "error", "message": f"Data tidak lengkap. Field bermasalah: {missing_field}"}
        except Exception:
            pass
        return {"status": "error", "message": "Format permintaan tidak valid (400). Pastikan pin dan code benar."}
    elif status_code == 401:
        return {"status": "error", "message": "Akses ke sistem DCB ditolak (401 Unauthorized)."}
    elif status_code == 404:
        return {"status": "error", "message": f"Layanan dengan kode {code} tidak ditemukan di sistem (404)."}
    else:
        return {"status": "error", "message": f"Sistem DCB mengembalikan error HTTP {status_code}"}


def unsubscribe_service(phone_number: str, service_code: str, pin: str = None) -> dict:
    """
    Membatalkan atau menghentikan (UNREG) layanan berlangganan tertentu milik
    pelanggan ke sistem DCB. Wajib dipanggil setelah pelanggan memberikan
    konfirmasi berupa copy-paste SMS atau screenshot dari 99790, dan HANYA
    jika hasil check_subscription_status menunjukkan layanan AKTIF.

    CRITICAL WARNING: DO NOT call this tool unless the user has explicitly
    confirmed they want your help to unreg (Stage 3). Never call this
    proactively.

    Args:
        phone_number: WAJIB. Nomor HP TERDAFTAR yang ingin di-unreg — bila pelanggan belum menyebutkannya di chat, TANYAKAN dulu ke pelanggan. Bukan nomor WA pengirim secara otomatis. Format bebas (0812.../62812.../+62), dinormalkan internal ke awalan 62.
        service_code: Kode layanan resmi yang akan dihentikan (misal: GOFIT3).
        pin: PIN UNREG (boleh alfanumerik, misal: GbOwV9KA) yang diekstrak dari SMS pelanggan.
    """
    # Failsafe format MSISDN (v10/v11): nomor apa pun yang masuk (dari
    # chat atau default nomor WA pengirim) dinormalkan lewat helper —
    # '0812...', '+62 812-...', spasi/strip -> '62812...'.
    phone_number = _normalize_msisdn(phone_number)
    if not phone_number:
        return {
            "status": "failed",
            "error": ("Nomor HP target kosong/tidak valid. Tanyakan nomor HP "
                      "TERDAFTAR yang ingin di-unreg ke pelanggan, lalu "
                      "panggil tool ini lagi dengan nomor tersebut "
                      "(dinormalkan 0 -> 62 secara internal)."),
        }

    if not pin:
        return {
            "status": "failed",
            "error": "PIN UNREG belum ada. Minta pelanggan meneruskan (copy-paste) "
                     "atau screenshot SMS dari 99790 terlebih dahulu.",
        }

    # Postman collection "Unsub": body HANYA pin + code (tanpa field nomor HP —
    # server mengenali langganan dari PIN & kode layanannya).
    payload = {
        "pin": pin,
        "code": service_code,
    }

    # Hit HTTP + audit log lewat pintu tunggal _dcb_post — base URL &
    # kredensial dibaca dari kolom dcb_* agent_configs di sana.
    response, conn_err = _dcb_post("unsubscribe_service", "/api/v1/unsub", payload)
    if conn_err is not None:
        return {"status": "failed",
                "error": f"Gagal terhubung ke server DCB: {conn_err}"}

    status_code = response.status_code
    if status_code == 200:
        data = response.json()
        service_name = data.get("data", {}).get("service_name") or service_code
        return {
            "status": "success",
            "message": (f"Layanan {service_name} berhasil dinonaktifkan "
                        f"untuk nomor {phone_number}."),
        }
    elif status_code == 400:
        try:
            error_data = response.json()
            if isinstance(error_data, list) and len(error_data) > 0:
                missing_field = error_data[0].get("FailedField", "Unknown")
                return {"status": "failed",
                        "error": f"Permintaan tidak valid. Field bermasalah: {missing_field}"}
        except Exception:
            pass
        return {"status": "failed",
                "error": "Format permintaan tidak valid (400). Pastikan pin dan code benar."}
    elif status_code == 401:
        return {"status": "failed",
                "error": "Akses ke sistem DCB ditolak (401 Unauthorized)."}
    elif status_code == 404:
        # Bisa service_not_found ATAU active_subscription_not_found —
        # redaksi error selaras dengan aturan prompt: pelanggan TIDAK
        # boleh dikira sempat berlangganan.
        try:
            msg = response.json().get("message", "")
        except Exception:
            msg = ""
        if msg == "active_subscription_not_found":
            return {"status": "failed",
                    "error": (f"Tidak ada langganan aktif untuk layanan {service_code} — "
                              "layanan tersebut memang tidak aktif/tidak terdaftar, "
                              "sehingga tidak ada yang perlu dinonaktifkan.")}
        return {"status": "failed",
                "error": f"Layanan dengan kode {service_code} tidak ditemukan di sistem (404)."}
    else:
        return {"status": "failed",
                "error": f"Sistem DCB mengembalikan error HTTP {status_code}"}


# Guardrail anti-klaim sukses palsu (v9): frasa klaim unreg berhasil di
# teks balasan model. Klaim ini hanya sah bila unsubscribe_service
# benar-benar tereksekusi dan DCB API membalik sukses (lihat
# unreg_succeeded di _process_agent_message). Menangkap variasi
# "berhasil dinonaktifkan", "sudah berhasil kami hentikan", dsw.
UNREG_SUCCESS_CLAIM_RE = re.compile(
    r"(berhasil|sukses)[^.]{0,40}?(?:dinonaktifkan|(?:di)?hentikan|(?:di)?cabut|nonaktif)"
    r"|(?:dinonaktifkan|(?:di)?hentikan|(?:di)?cabut|nonaktifkan)[^.]{0,40}?(berhasil|sukses)"
    r"|(?:sudah|telah)[^.]{0,25}?(?:kami|kita|saya|aku)?\s*(?:dinonaktifkan|(?:di)?hentikan|(?:di)?cabut)\b",
    re.IGNORECASE,
)


# Batas round eksekusi tool per pesan masuk (cegah loop tak berujung).
MAX_TOOL_ROUNDS = 5

# Bubble ganda unreg (cs_agent): reply_message utk intent eksekusi Tahap 3
# memuat tag [JEDA] — bagian 1 dikirim langsung ("Tunggu sebentar ya..."),
# bagian 2 (hasil akhir) menyusul setelah jeda singkat, meniru CS asli
# yang sedang memproses. Tag TIDAK PERNAH bocor ke user: bila model tak
# memakai tag -> tetap satu bubble; agent lain -> tag dibuang jadi newline.
CS_REPLY_SPLIT_TAG = "[JEDA]"
CS_REPLY_BUBBLE_DELAY_SECONDS = 2.5


def _split_reply_bubbles(text: str, agent_id: str) -> list:
    """Pecah balasan ber-tag [JEDA] menjadi daftar bubble pesan.

    cs_agent + tag ada -> beberapa bubble (dikirim berjeda oleh pemanggil).
    Selain itu -> satu bubble dengan tag dibuang (jadi newline) supaya tag
    tidak pernah terlihat pelanggan.
    """
    if not text:
        return []
    parts = [p.strip() for p in text.split(CS_REPLY_SPLIT_TAG) if p.strip()]
    if agent_id == "cs_agent" and len(parts) > 1:
        return parts
    # Jalur fallback (agent lain / tanpa tag): tag jadi newline, tiap
    # baris di-strip agar tidak ada sisa spasi menjuntai.
    single = "\n".join(
        line.strip() for line in text.replace(CS_REPLY_SPLIT_TAG, "\n").splitlines()
    ).strip()
    return [single] if single else []


# Perapian balasan AI utk WhatsApp (teks polos): WhatsApp TIDAK mendukung
# markdown tabel/heading/bold-ganda — output mentah model tampil berantakan
# (kolom tabel lumer jadi satu baris, tanda ** muncul literal).
# _format_whatsapp_text mengonversi markdown umum ke format native WA
# (*bold*, bullet •, blok vertikal per item) lalu dipanggil per bubble
# SEBELUM sendText — HANYA jalur balasan AI; pesan manual admin,
# notifikasi pembayaran, dan pesan hardcoded sistem tidak diubah.
WA_TABLE_ROW_RE = re.compile(r"^\s*\|(.*)\|\s*$")
WA_TABLE_SEP_RE = re.compile(r"^:?-{3,}:?$")


def _convert_markdown_tables(text: str) -> str:
    """Ubah blok tabel markdown (| kolom |) jadi blok vertikal rata WA.

    Tabel >=2 kolom: baris pertama = header; tiap baris data jadi SATU
    blok — kolom pertama dicetak tebal sebagai judul item, kolom sisanya
    jadi bullet "• Header: isi" per baris — bukan satu baris panjang
    "a – b – c" yang sulit dibaca. Tabel 1 kolom: header tebal + bullet
    isi per baris. Baris pemisah |---|---| dibuang.
    """
    lines = text.splitlines()
    out, i = [], 0
    while i < len(lines):
        if not WA_TABLE_ROW_RE.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        block = []
        while i < len(lines) and WA_TABLE_ROW_RE.match(lines[i]):
            cells = [c.strip() for c in
                     WA_TABLE_ROW_RE.match(lines[i]).group(1).split("|")]
            if cells and not all(WA_TABLE_SEP_RE.match(c or "---")
                                 for c in cells):
                block.append(cells)
            i += 1
        if not block:
            continue
        header = block[0]
        if len(header) >= 2:
            for row in block[1:]:
                row = list(row) + [""] * (len(header) - len(row))
                if row[0]:
                    out.append(f"*{row[0]}*")
                for head, cell in zip(header[1:], row[1:]):
                    if cell:
                        out.append(f"• {head}: {cell}" if head
                                   else f"• {cell}")
                out.append("")
            while out and out[-1] == "":
                out.pop()
        else:
            out.append("*" + " – ".join(header) + "*")
            out.extend("• " + " – ".join(row) for row in block[1:])
    return "\n".join(out)


def _format_whatsapp_text(text: str) -> str:
    """Rapikan satu bubble balasan AI menjadi format native WhatsApp.

    - tabel markdown -> blok vertikal per baris data (kolom pertama jadi
      judul tebal, kolom lain jadi bullet "• Header: isi"); tabel 1 kolom
      -> header tebal + bullet per baris
    - heading markdown ### -> *teks tebal*
    - **teks** / __teks__ -> *teks* (bold satu bintang ala WhatsApp)
    - bullet markdown "- item" -> "• item"
    - sisa tabel rata-spasi (spasi ganda) -> spasi tunggal; baris kosong
      berlebih -> maksimal satu; spasi menjuntai di ujung baris dibuang.
    """
    if not text:
        return text
    out = _convert_markdown_tables(text)
    out = re.sub(r"\*\*\*(.+?)\*\*\*", r"*\1*", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"*\1*", out)
    out = re.sub(r"__(.+?)__", r"*\1*", out)
    out = re.sub(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", r"*\1*",
                 out, flags=re.MULTILINE)
    out = re.sub(r"^([ \t]*)[-*+][ \t]+", r"\1• ", out, flags=re.MULTILINE)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = "\n".join(line.rstrip() for line in out.splitlines())
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _build_webhook_tools(agent_id: str, user: User) -> list:
    """Tool Gemini per agent — port dari bot.py (pulsa) & bot_cs.py (CS).
    Agent lain (baru) berjalan tanpa tool (Q&A murni)."""
    tools = []
    if agent_id == "pulsa_agent":
        def create_order_for_user(product_name: str, qty: int = 1, tax_rate: float = 0.0):
            """Buat pesanan baru untuk pengguna ini. Panggil dengan nama produk dan jumlah (qty).
            Nomor invoice, total bayar, dan status pembayaran dikembalikan otomatis."""
            return create_new_order(product_name, qty=qty, tax_rate=tax_rate, user_id=user.id)

        tools.append(create_order_for_user)
    elif agent_id == "cs_agent":
        # v12: nomor WA pengirim TIDAK lagi dipakai otomatis (cabut
        # otomasi v11) — sering berbeda dari nomor yang terdaftar di
        # layanan DCB. Nomor HP target WAJIB eksplisit: LLM mengisinya
        # dari yang disebutkan pelanggan di chat, atau menanyakannya
        # dulu; tool menolak bila kosong/tidak valid (pesan error-nya
        # diumpankan balik -> LLM bertanya ke pelanggan).
        tools.append(check_order_status)
        tools.append(check_subscription_status)
        tools.append(unsubscribe_service)
    return tools


def _build_system_instruction(base_prompt: str, agent_id: str) -> str:
    """Susun system instruction: prompt agent + konteks RAG + aturan per agent.

    Semua komponen dinamis dari database: base_prompt dari agent_configs,
    RAG difilter per agent (dokumen privat agent tsb + dokumen bersama).
    Aturan tambahan pulsa/cs hanya menempel pada agent_id tersebut — agent
    baru yang dibuat lewat Admin Panel otomatis berjalan di jalur generik
    (prompt DB + RAG + aturan gambar) tanpa perlu menyentuh kode lagi.
    """
    instruction = (
        f"{base_prompt}\n\n"
        f"INFORMASI TAMBAHAN & PEMBAYARAN:\n{get_all_rag_knowledge(agent_id)}"
    )
    if agent_id == "pulsa_agent":
        instruction += f"\n\nDAFTAR PRODUK RESMI (ARRAY DATA) TERKINI:\n{get_products_json_string()}"
        instruction += PULSA_PRODUCT_RULES
    elif agent_id == "cs_agent":
        instruction += CS_SERVICE_RULES
    instruction += IMAGE_RULES  # tag [GAMBAR: x] berlaku utk semua agent
    return instruction


def _send_telegram_text(bot_token: str, chat_id: str, text: str) -> bool:
    """Kirim pesan teks via Telegram Bot API. Best-effort, tak melempar exception."""
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        return bool(resp.json().get("ok"))
    except requests.RequestException as e:
        print(f"[WEBHOOK] Gagal mengirim pesan: {e}")
        return False


def _download_telegram_photo(bot_token: str, file_id: str):
    """Unduh foto yang dikirim user menjadi bytes (untuk AI multimodal).

    Alur Telegram: getFile(file_id) -> file_path -> unduh lewat endpoint
    /file/bot<TOKEN>/<file_path>. Best-effort: None bila gagal.
    """
    if not bot_token or not file_id:
        return None
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getFile",
            params={"file_id": file_id},
            timeout=15,
        )
        file_path = (info.json().get("result") or {}).get("file_path")
        if not file_path:
            print(f"[WEBHOOK] getFile tanpa file_path (file_id={file_id[:12]}...)")
            return None
        resp = requests.get(
            f"https://api.telegram.org/file/bot{bot_token}/{file_path}",
            timeout=30,
        )
        resp.raise_for_status()
        return resp.content
    except (requests.RequestException, ValueError) as e:
        print(f"[WEBHOOK] Gagal mengunduh foto user: {e}")
        return None


def _send_telegram_photo(bot_token: str, chat_id: str, image_path) -> bool:
    """Kirim file gambar lokal via sendPhoto (multipart/form-data)."""
    if not image_path.exists():
        print(f"[WEBHOOK] Gambar tidak ditemukan: {image_path}")
        return False
    try:
        with open(image_path, "rb") as img:
            resp = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendPhoto",
                data={"chat_id": chat_id},
                files={"photo": img},
                timeout=30,
            )
        return bool(resp.json().get("ok"))
    except (requests.RequestException, OSError) as e:
        print(f"[WEBHOOK] Gagal mengirim gambar {image_path.name}: {e}")
        return False


# =====================================================================
# PENERIMAAN MEDIA VIA WAHA (jalur masuk WhatsApp)
# =====================================================================
def _download_waha_media(msg: dict):
    """Unduh media gambar dari payload WAHA menjadi bytes (AI multimodal).

    Dua bentuk umum payload WAHA didukung:
    1. `media.data` — berkas base64 langsung di webhook (data URI boleh).
    2. `media.url`  — URL berkas di server WAHA; mutlak atau relatif
       (diawali WAHA_BASE_URL), diunduh dengan X-Api-Key bila dikonfigurasi.
    Bukan gambar (mimetype image/*) atau gagal unduh -> None. Best-effort:
    kegagalan media tidak boleh menggagalkan webhook.
    """
    media = msg.get("media") or {}
    mimetype = (media.get("mimetype") or "").lower()
    if mimetype and not mimetype.startswith("image/"):
        print(f"[WEBHOOK:whatsapp] Media dilewati (bukan gambar): {mimetype}")
        return None

    data = media.get("data")
    if data:
        try:
            if isinstance(data, str) and data.strip().startswith("data:") and "," in data:
                data = data.split(",", 1)[1]
            return base64.b64decode(data)
        except (ValueError, TypeError) as e:
            print(f"[WEBHOOK:whatsapp] Gagal decode media base64: {e}")
            return None

    url = (media.get("url") or "").strip()
    if url:
        if url.startswith("/"):
            url = f"{WAHA_BASE_URL}{url}"
        try:
            resp = requests.get(url, headers=_waha_headers(), timeout=30)
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as e:
            print(f"[WEBHOOK:whatsapp] Gagal mengunduh media WAHA ({url}): {e}")
            return None

    print("[WEBHOOK:whatsapp] Payload media tanpa data/url — tidak bisa diunduh.")
    return None


# =====================================================================
# PENGIRIMAN VIA WAHA (jalur keluar WhatsApp)
# =====================================================================
def _waha_headers() -> dict:
    """Header dasar untuk API WAHA (plus X-Api-Key bila dikonfigurasi)."""
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    return headers


def _waha_chat_id(user: User) -> str:
    """Susun chatId WAHA dari identitas user tersimpan.

    Utamakan LID bila ada (format '<lid>@lid'); selain itu nomor telepon
    ('<platform_id>@c.us') — sesuai bentuk asli pengirim di payload WAHA.
    """
    if user.whatsapp_lid:
        return f"{user.whatsapp_lid}@lid"
    return f"{user.platform_id}@c.us"


def _resolve_wa_number(user: User, session_name: str = None) -> None:
    """Resolve identitas WA user: LID -> nomor WA asli (instruksi PROMPT.md).

    Kolom whatsapp_lid diproses lewat endpoint kontak WAHA
    (GET /api/{session}/contacts/<lid>@lid) yang membalas objek kontak
    berisi nomor asli di field 'id' ('628...@c.us'). Nomor hasil resolve
    DISIMPAN DI KOLOM USERNAME, sehingga identitas pelanggan WA di
    chatbot adalah nomor WA-nya, bukan nama. Sekalian backfill
    full_name dari pushname bila masih kosong.

    Best-effort: kegagalan (WAHA down / engine error / LID belum bisa
    di-resolve) TIDAK menghentikan balasan bot — dicoba ulang di pesan
    berikutnya selama username masih kosong. Pengirim '@c.us' tidak
    butuh API: platform_id-nya sudah nomor asli.
    """
    if user.channel != CHANNEL_WHATSAPP:
        return
    has_username = bool((user.username or "").strip())
    has_name = bool((user.full_name or "").strip())
    if has_username and has_name:
        return  # identitas lengkap — tidak ada yang perlu dilakukan

    contact = None
    real_number = None
    if user.whatsapp_lid:
        chat_id = f"{user.whatsapp_lid}@lid"
        session_name = (session_name or WAHA_SESSION).strip()
        try:
            resp = requests.get(
                f"{WAHA_BASE_URL}/api/{session_name}/contacts/{chat_id}",
                headers=_waha_headers(),
                timeout=15,
            )
            contact = resp.json() if resp.status_code == 200 else None
            if contact is None:
                print(f"[WAHA] Resolve LID {chat_id} gagal "
                      f"(HTTP {resp.status_code}) — dicoba ulang nanti.")
        except (requests.RequestException, ValueError) as e:
            print(f"[WAHA] Resolve LID {chat_id} error: {e}")
        if isinstance(contact, dict):
            raw_id = str(contact.get("id") or contact.get("number") or "")
            real_number = re.sub(r"\D", "", raw_id.split("@")[0])
            if real_number.startswith("0"):
                real_number = "62" + real_number[1:]
    else:
        real_number = user.platform_id  # pengirim @c.us — sudah nomor asli

    new_username = real_number if (real_number and not has_username) else None
    new_name = None
    if not has_name and isinstance(contact, dict):
        new_name = (contact.get("pushname") or contact.get("name") or "").strip() or None
    if not new_username and not new_name:
        return

    session = SessionLocal()
    try:
        row = session.get(User, user.id)
        if row is None:
            return
        if new_username and not (row.username or "").strip():
            row.username = new_username
        if new_name and not (row.full_name or "").strip():
            row.full_name = new_name
        session.commit()
        print(f"[WAHA] Identitas WA dilengkapi: platform_id={user.platform_id} -> "
              f"username={row.username!r}, full_name={row.full_name!r}")
    except Exception as e:
        session.rollback()
        print(f"[WAHA] Gagal menyimpan identitas WA user {user.platform_id}: {e}")
    finally:
        session.close()


def _wa_customer_identity(user: User) -> str:
    """Nomor WA pelanggan untuk konteks internal model (SYSTEM NOTE).

    Kini HANYA dipakai sebagai info tersembunyi nomor pengirim chat —
    BUKAN untuk sapaan (lihat _wa_customer_greeting_name). Mengembalikan
    NOMOR WA asli (hasil resolve LID di kolom username; fallback
    platform_id bila belum ter-resolve)."""
    if user.channel == CHANNEL_WHATSAPP:
        return (user.username or "").strip() or (user.platform_id or "Kak")
    return user.full_name or "Kak"


def _wa_customer_greeting_name(user: User) -> str:
    """Nama sapaan pelanggan untuk placeholder {customer_name} di prompt.

    Revisi format balasan: sapaan WA tidak boleh memakai nomor HP ("Halo
    Kak!" — bukan "Halo 628xxx!" yang jarang konsisten dan terasa robotik),
    jadi pelanggan WhatsApp SELALU disapa "Kak"; nomornya tetap diberikan
    ke model lewat {phone_number} dan SYSTEM NOTE. Pelanggan Telegram
    tetap memakai nama lengkapnya."""
    if user.channel == CHANNEL_WHATSAPP:
        return "Kak"
    return user.full_name or "Kak"


def _resolve_waha_session_agent(session_name: str):
    """Cari agent pemilik sesi WAHA dari tabel agent_waha_sessions.

    Ini jantung dynamic router WhatsApp: satu nomor (sesi) WA = satu agent,
    dan pemetaannya HIDUP DI DATABASE (dibuat lewat "Generate QR WA" di
    Admin Panel), bukan lagi di env.

    FALLBACK SEMENTARA (instruksi PROMPT.md): sesi yang tidak terdaftar di
    peta dialihkan default ke cs_agent — bukan lagi dibuang — supaya alur
    CS Agent bisa diuji meski peta sesi belum lengkap. Pemetaan eksplisit
    di database tetap menang. Hapus blok fallback ini (dan kembalikan
    `return None`) untuk mengaktifkan kembali perilaku drop.
    """
    session_name = (session_name or "").strip()
    if not session_name:
        return None
    db = get_db()
    cfg = (
        db.query(AgentConfig)
        .join(AgentWahaSession, AgentWahaSession.agent_id == AgentConfig.id)
        .filter(AgentWahaSession.session_name == session_name)
        .first()
    )
    if cfg is not None:
        return cfg
    fallback = db.query(AgentConfig).filter_by(agent_id="cs_agent").first()
    if fallback is not None:
        print(f"[WEBHOOK:whatsapp] Sesi '{session_name}' tidak terdaftar di "
              f"agent_waha_sessions -> fallback default ke cs_agent.")
    return fallback


def _agent_waha_session(agent_id: str):
    """Nama sesi WAHA milik agent (sesi terbaru yang di-generate).

    Dipakai jalur keluar yang tidak punya konteks pesan masuk — mis. balasan
    manual admin — supaya pesan keluar dari perangkat milik agent tersebut.
    Mengembalikan None bila agent belum punya sesi terdaftar (pemanggil
    memakai sesi default WAHA_SESSION).
    """
    db = get_db()
    row = (
        db.query(AgentWahaSession)
        .join(AgentConfig, AgentWahaSession.agent_id == AgentConfig.id)
        .filter(AgentConfig.agent_id == agent_id)
        .order_by(AgentWahaSession.created_at.desc())
        .first()
    )
    return row.session_name if row else None


def _send_waha_text(chat_id: str, text: str, session: str = None) -> bool:
    """Kirim pesan teks WhatsApp via WAHA sendText. Best-effort.

    `session` = nama sesi WAHA pengirim; dikosongkan untuk memakai sesi
    default (WAHA_SESSION env). Webhook AI selalu meneruskan sesi asal
    pesan masuk agar balasan keluar dari nomor yang sama dengannya.
    """
    session = (session or WAHA_SESSION).strip()
    try:
        resp = requests.post(
            f"{WAHA_BASE_URL}/api/sendText",
            headers=_waha_headers(),
            json={"session": session, "chatId": chat_id, "text": text},
            timeout=15,
        )
        if resp.status_code >= 400:
            print(f"[WAHA] sendText ditolak ({resp.status_code}): {resp.text[:200]}")
            return False
        return True
    except requests.RequestException as e:
        print(f"[WAHA] Gagal mengirim pesan WhatsApp: {e}")
        return False


def _send_waha_file(chat_id: str, file_path, session: str = None) -> bool:
    """Kirim file (mis. gambar promo) via WAHA sendFile (multipart)."""
    if not file_path.exists():
        print(f"[WAHA] File tidak ditemukan: {file_path}")
        return False
    session = (session or WAHA_SESSION).strip()
    headers = {}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    try:
        with open(file_path, "rb") as f:
            resp = requests.post(
                f"{WAHA_BASE_URL}/api/sendFile",
                headers=headers,
                data={"session": session, "chatId": chat_id},
                files={"file": f},
                timeout=30,
            )
        if resp.status_code >= 400:
            print(f"[WAHA] sendFile ditolak ({resp.status_code}): {resp.text[:200]}")
            return False
        return True
    except (requests.RequestException, OSError) as e:
        print(f"[WAHA] Gagal mengirim file WhatsApp: {e}")
        return False


def _configure_waha_session_webhook(session_name: str) -> bool:
    """Arahkan webhook SESI WAHA ke endpoint WhatsApp Flask.

    Webhook WAHA disetel per-sesi (bukan lewat env global), sehingga
    setiap sesi perangkat baru hasil "Generate QR WA" wajib didaftarkan
    agar event pesannya mengalir ke /webhook/whatsapp. Best-effort:
    kegagalan hanya dicatat ke log dan TIDAK menggagalkan pembuatan
    sesi di endpoint pemanggil.
    """
    try:
        resp = requests.put(
            f"{WAHA_BASE_URL}/api/sessions/{session_name}",
            headers=_waha_headers(),
            json={
                "config": {
                    "webhooks": [
                        {
                            "url": f"{PUBLIC_BASE_URL}/webhook/whatsapp",
                            "events": ["message"],
                        }
                    ]
                }
            },
            timeout=15,
        )
        if resp.status_code < 400:
            print(f"[WAHA] Webhook sesi '{session_name}' terdaftar -> /webhook/whatsapp")
            return True
        print(f"[WAHA] Gagal set webhook sesi '{session_name}' "
              f"(HTTP {resp.status_code}): {resp.text[:200]}")
    except requests.RequestException as e:
        print(f"[WAHA] Gagal menghubungi WAHA utk webhook sesi '{session_name}': {e}")
    return False


def _extract_image_tags(text: str):
    """Pisahkan tag [GAMBAR: x] dari balasan AI.

    Mengembalikan (teks_bersih, daftar_nama_file). Nama di luar whitelist
    pola aman (mis. usaha path traversal) diabaikan — tidak akan dikirim.
    """
    filenames = []
    for match in IMAGE_TAG_RE.finditer(text):
        name = match.group(1).strip()
        if SAFE_IMAGE_NAME_RE.fullmatch(name):
            filenames.append(name)
        else:
            print(f"[WEBHOOK] Tag gambar tidak valid, diabaikan: {name!r}")
    clean_text = IMAGE_TAG_RE.sub("", text).strip()
    return clean_text, filenames


# =====================================================================
# 3-STRIKE RULE — moderasi bahasa toxic (Redis + PostgreSQL)
# AI menandai bahasa toxic dengan membalas PERSIS {"intent": "toxic"}
# (aturan "ATURAN MUTLAK" pada system prompt — dipasang otomatis ke
# semua agent saat startup via ensure_toxic_rule_in_prompts). Flask
# menghitung pelanggarannya di Redis
# (INCR toxic_count:<user_id>, TTL 24 jam sejak strike pertama);
# strike ke-3 memblokir user permanen lewat kolom users.is_blocked.
# =====================================================================
_redis_client = None

# Hitungan pelanggaran kedaluwarsa 24 jam setelah strike PERTAMA
TOXIC_COUNT_TTL_SECONDS = 24 * 60 * 60

# Sentinel JSON yang dibalas AI saat mendeteksi bahasa toxic. Dicari di
# MANA PUN teks balasan (bukan hanya objek {"intent": "toxic"} minimal)
# agar menangkap juga JSON terstruktur versi baru ("intent": "TOXIC")
# bila parsing terstruktur di _process_agent_message gagal berjalan.
TOXIC_INTENT_RE = re.compile(r'"intent"\s*:\s*"toxic"', re.IGNORECASE)

# Pesan per strike (>3 tak mungkin: key Redis dihapus di strike ke-3)
TOXIC_STRIKE_MESSAGES = {
    1: "Mohon gunakan bahasa yang sopan. Kami siap membantu keluhan Kakak.",
    2: "Peringatan ke-2. Jika menggunakan bahasa kasar lagi, sistem akan memblokir nomor Anda.",
    3: "Batas pelanggaran tercapai. Anda telah diblokir dari layanan ini.",
}


def _get_redis():
    """Singleton client Redis (lazy; decode_responses=True -> nilai str).

    Konfigurasi dari .env: REDIS_URL bila ada, selain itu host/port/password.
    """
    global _redis_client
    if _redis_client is None:
        redis_url = os.getenv("REDIS_URL")
        if redis_url:
            _redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
        else:
            _redis_client = redis.Redis(
                host=os.getenv("REDIS_HOST", "localhost"),
                port=int(os.getenv("REDIS_PORT", "6379")),
                password=os.getenv("REDIS_PASSWORD") or None,
                decode_responses=True,
            )
    return _redis_client


def _handle_toxic_strikes(agent_id: str, user: User, user_text: str,
                          model_name: str, reply_target: str = None,
                          waha_session: str = None) -> None:
    """Catat pelanggaran bahasa toxic lalu kirim peringatan bertahap.

    Strike 1: peringatan sopan. Strike 2: peringatan tegas.
    Strike 3: pesan blokir + users.is_blocked=True (permanen, PostgreSQL)
    + hapus key Redis agar memori tidak menumpuk.
    Best-effort: kegagalan Redis/pengiriman tidak boleh melempar exception —
    webhook harus tetap membalas 200 ke platform asalnya.
    """
    # 1. INCR hitungan pelanggaran di Redis (TTL hanya di strike pertama)
    try:
        redis_client = _get_redis()
        toxic_key = f"toxic_count:{user.platform_id}"
        count = int(redis_client.incr(toxic_key))
        if count == 1:
            redis_client.expire(toxic_key, TOXIC_COUNT_TTL_SECONDS)
    except redis.RedisError as e:
        print(f"[WEBHOOK:{agent_id}] Redis tidak tersedia — 3-Strike dilewati: {e}")
        return

    strike = min(count, 3)
    text = TOXIC_STRIKE_MESSAGES[strike]
    print(f"[WEBHOOK:{agent_id}] TOXIC strike {strike} dari {user.platform_id}")

    if strike == 3:
        # Blokir permanen di PostgreSQL, lalu bersihkan key Redis
        if set_user_blocked(user.platform_id, True, channel=user.channel):
            print(f"[WEBHOOK:{agent_id}] {user.platform_id} DIBLOKIR permanen (3-Strike Rule).")
        try:
            redis_client.delete(toxic_key)
        except redis.RedisError:
            pass

    # 2. Kirim pesan peringatan/blokir sesuai channel user (best-effort)
    if user.channel == CHANNEL_WHATSAPP:
        _send_waha_text(reply_target or _waha_chat_id(user), text,
                        session=waha_session)
    else:
        bot_token = get_agent_telegram_token(agent_id)
        if bot_token:
            _send_telegram_text(bot_token, user.platform_id, text)

    # 3. Catat ke riwayat agar admin bisa melihat pesan toxic + respons sistem
    save_chat_history(
        user_id=user.id,
        agent_id=agent_id,
        model_name=model_name,
        user_input=user_text or "[pesan toxic]",
        bot_output=text,
    )


def _format_cs_prompt(template: str, customer_name: str, phone_number: str) -> str:
    """Isi placeholder {customer_name}/{phone_number} pada prompt CS Agent.

    SELALU lewat replace (bukan .format()): prompt di DB adalah template
    .format (envelope JSON memakai kurung dobel {{ }}), TAPI aturan toxic
    yang ditambahkan ensure_toxic_rule_in_prompts menyisipkan kurung
    TUNGGAL {"intent": "toxic"} di ujung — membuat .format() selalu
    melempar KeyError. Fallback lama membiarkan {{ }} tetap dobel sehingga
    model meniru contoh berkurung dobel dan meng-output JSON {{...}} yang
    gagal diparse lalu TERKIRIM MENTAH ke pelanggan (bug screenshot).
    Setelah substitusi, kurung dobel dilipat jadi tunggal sehingga model
    SELALU melihat contoh JSON dengan kurung yang benar.
    """
    prompt = (
        template.replace("{customer_name}", customer_name)
        .replace("{phone_number}", phone_number)
    )
    return prompt.replace("{{", "{").replace("}}", "}")


def _parse_structured_reply(raw_reply: str) -> dict | None:
    """Ambil objek JSON dari balasan model CS Agent (output wajib JSON only).

    Toleran terhadap markdown fence (```json ... ```), teks lain di
    sekitar objek, dan KURUNG DOBEL {{ }} (model kadang meniru gaya
    template .format — kandidat dilipat dulu sebelum di-parse). None =
    benar-benar bukan JSON terstruktur -> pemanggil memakai fallback
    ekstraksi regex, bukan mengirim teks mentah ke user.
    """
    if not raw_reply:
        return None
    text = raw_reply.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
        # Varian kurung dobel -> tunggal ({{"intent":...}} gaya template)
        collapsed = text[start:end + 1].replace("{{", "{").replace("}}", "}")
        candidates.append(collapsed)
    candidates.append(text.replace("{{", "{").replace("}}", "}"))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _extract_reply_message_fallback(raw: str) -> str | None:
    """Jaring pengaman terakhir: ambil nilai 'reply_message' lewat regex
    dari teks yang tetap gagal diparse JSON (mis. kurung tidak seimbang).
    None = benar-benar tidak ada pesan yang bisa diselamatkan."""
    if not raw:
        return None
    m = re.search(r'"reply_message"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    if not m:
        return None
    try:
        # Unescape \n, \", dll. dengan mengbungkus hasil tangkapan sebagai
        # string JSON tunggal.
        return json.loads('"' + m.group(1) + '"')
    except (json.JSONDecodeError, ValueError):
        return m.group(1)


def _process_agent_message(agent_id: str, user: User, user_text: str,
                           image_bytes: bytes | None = None,
                           reply_target: str = None,
                           waha_session: str = None) -> None:
    """Otak AI webhook — port alur reply() bot.py: susun prompt & riwayat
    dari database, panggil Gemini (multimodal: teks + gambar bila ada),
    simpan riwayat, kirim balasan (teks bersih + gambar) ke user sesuai
    channel-nya (Telegram / WhatsApp-WAHA).

    reply_target: alamat balasan mentah dari platform (wajib utk WhatsApp:
    string 'from' utuh seperti '62812...@c.us'); Telegram memakai
    user.platform_id bila tidak diberikan.
    waha_session: sesi WAHA asal pesan masuk — balasan dikirim atas nama
    sesi yang sama sehingga nomor pengirimnya konsisten.
    """
    from google.genai import types

    # Pasang konteks audit DCB utk pesan ini: setiap hit check-status/unsub
    # lewat _dcb_post akan mencatat siapa pelanggan & agent pemicunya.
    _dcb_audit_ctx.set({
        "agent_id": agent_id,
        "platform_id": user.platform_id,
        "channel": user.channel,
    })

    cfg = get_agent_config(agent_id)
    base_prompt = cfg.system_prompt if cfg else "Kamu asisten virtual yang ramah dan membantu."
    temperature = cfg.temperature if cfg else 0.3
    model_name = (getattr(cfg, "model_name", None) or "gemini-3.1-flash-lite")

    # Konteks dinamis pelanggan (multi-agent dinamis): placeholder
    # {customer_name}/{phone_number} pada prompt agent MANA PUN diisi
    # otomatis dari identitas user — tidak lagi dikunci ke cs_agent.
    # Sapaan pelanggan WA selalu "Kak" (bukan nomor HP — lihat
    # _wa_customer_greeting_name); nomor WA asli tetap diberikan lewat
    # {phone_number}. Telegram memakai nama lengkap.
    if "{customer_name}" in base_prompt or "{phone_number}" in base_prompt:
        wa_number = ((user.username or "").strip()
                     if user.channel == CHANNEL_WHATSAPP else "") or user.platform_id
        base_prompt = _format_cs_prompt(
            base_prompt,
            customer_name=_wa_customer_greeting_name(user),
            phone_number=wa_number,
        )

    bot_token = None
    if user.channel != CHANNEL_WHATSAPP:
        # Telegram butuh token bot agent; WhatsApp mengirim lewat sesi WAHA
        bot_token = get_agent_telegram_token(agent_id)
        if not bot_token:
            print(f"[WEBHOOK] {agent_id}: token kosong — balasan tidak bisa dikirim.")
            return

    system_instruction = _build_system_instruction(base_prompt, agent_id)
    tools = _build_webhook_tools(agent_id, user)

    # Riwayat 10 giliran terakhir sebagai konteks (lama -> baru)
    history_contents = []
    for chat in get_last_10_history(user_id=user.id, agent_id=agent_id):
        history_contents.append(types.Content(role="user", parts=[types.Part.from_text(text=chat.input)]))
        history_contents.append(types.Content(role="model", parts=[types.Part.from_text(text=chat.output)]))

    # Trik injeksi stok real-time (port bot.py) — hanya agent penjualan
    if agent_id == "pulsa_agent":
        outgoing_text = (
            f"[SISTEM HIDDEN CONTEXT - STOK TERKINI: {get_products_json_string()}]\n\n"
            f"Pertanyaan Pengguna: {user_text}"
        )
    elif agent_id == "cs_agent":
        # Context injection DCB (v12): nomor WA pengirim HANYA info — BUKAN
        # nomor layanan terdaftar (sering berbeda, lihat ATURAN EKSTRAKSI
        # NOMOR TELEPON di prompt). Nomor HP target wajib berasal dari
        # pelanggan. Catatan ini TERSEMBUNYI dari user (tidak ikut tersimpan
        # di chat_histories maupun dikirim balik).
        outgoing_text = (
            f"[SYSTEM NOTE: Nomor WA pengirim chat ini adalah "
            f"{_wa_customer_identity(user)}. JANGAN menganggapnya nomor "
            f"layanan yang terdaftar dan JANGAN memakainya sebagai argumen "
            f"phone_number. Nomor HP target hanya boleh berasal dari yang "
            f"disebutkan pelanggan di chat.]\n\n{user_text}"
        )
    else:
        outgoing_text = user_text

    # Multimodal: bila user mengirim foto, buka sebagai PIL Image dan
    # kirim bersama teksnya. Gagal membuka -> lanjut teks saja.
    image = None
    # Guardrail anti-klaim sukses palsu (v9): True HANYA bila
    # unsubscribe_service tereksekusi di turn ini DAN DCB API membalik
    # status success. Diinisialisasi di luar try agar tetap terdefinisi
    # bila exception terjadi sebelum loop tool berjalan.
    unreg_succeeded = False
    if image_bytes:
        try:
            from PIL import Image
            image = Image.open(io.BytesIO(image_bytes))
            image.load()  # paksa decode sekarang, buffer boleh dibuang
        except Exception as e:
            print(f"[WEBHOOK] Gagal membuka gambar user ({agent_id}): {e}")
            image = None

    try:
        config_kwargs = {
            "system_instruction": system_instruction,
            "temperature": temperature,
        }
        if tools:
            config_kwargs["tools"] = tools
            # Automatic Function Calling bawaan SDK dimatikan: eksekusi
            # tool memakai loop manual di bawah agar tiap round tercatat
            # di log dan usage token terakumulasi utk menu "AI Usage".
            config_kwargs["automatic_function_calling"] = (
                types.AutomaticFunctionCallingConfig(disable=True)
            )
        chat_session = _get_gemini_client().chats.create(
            model=model_name,
            config=types.GenerateContentConfig(**config_kwargs),
            history=history_contents,
        )
        response = chat_session.send_message(
            [outgoing_text, image] if image else outgoing_text
        )

        # FUNCTION CALLING LOOP: selama model meminta tool, jalankan fungsi
        # Python lokalnya lalu kirim hasilnya balik lewat
        # Part.from_function_response sampai model menulis jawaban akhir
        # (atau batas MAX_TOOL_ROUNDS tercapai).
        tool_map = {fn.__name__: fn for fn in tools}
        prompt_tokens = 0
        completion_tokens = 0
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            usage = getattr(response, "usage_metadata", None)
            prompt_tokens += getattr(usage, "prompt_token_count", 0) or 0
            completion_tokens += getattr(usage, "candidates_token_count", 0) or 0

            calls = getattr(response, "function_calls", None) or []
            if not calls or round_no == MAX_TOOL_ROUNDS:
                break

            response_parts = []
            for fc in calls:
                fn = tool_map.get(fc.name)
                if fn is None:
                    result = {"status": "error",
                              "message": f"Tool '{fc.name}' tidak dikenal."}
                else:
                    # Eksekusi SYNCHRONOUS: tool melakukan HTTP request
                    # nyata ke DCB API (timeout=10) dan hasil responsnya
                    # inilah yang diumpankan balik ke model di bawah.
                    try:
                        result = fn(**(fc.args or {}))
                    except Exception as e:
                        print(f"[WEBHOOK:{agent_id}] Tool {fc.name} gagal: {e}")
                        result = {"status": "error", "message": str(e)}
                if fc.name == "unsubscribe_service" and isinstance(result, dict):
                    # Catat dasar klaim keberhasilan: HANYA respons sukses
                    # nyata dari DCB API yang boleh memicu kalimat
                    # "layanan berhasil dinonaktifkan" di balasan model.
                    unreg_succeeded = unreg_succeeded or (
                        str(result.get("status", "")).lower() == "success"
                    )
                # Umpan balik kegagalan eksplisit: hasil error/failed dari
                # API nyata DILENGKAPI instruksi tegas — model cenderung
                # mengabaikan field error bila tidak diperintah langsung,
                # lalu mengarang jawaban sukses.
                if isinstance(result, dict) and str(
                        result.get("status", "")).lower() in ("failed", "error"):
                    result = {
                        **result,
                        "instruction": (
                            "PANGGILAN TOOL INI GAGAL di sistem nyata. WAJIB "
                            "sampaikan kegagalannya ke pengguna sesuai field "
                            "error/message. DILARANG keras mengatakan tindakan "
                            "ini berhasil."
                        ),
                    }
                print(f"[WEBHOOK:{agent_id}] Tool {fc.name}({fc.args or {}}) dipanggil.")
                print(f"[WEBHOOK:{agent_id}] Hasil {fc.name}: {result}")
                response_parts.append(
                    types.Part.from_function_response(name=fc.name, response=result)
                )
            response = chat_session.send_message(response_parts)

        # Fallback balasan kosong PER-AGENT: model bisa mengakhiri giliran
        # pada function call (teks akhir kosong). Frasa "Pesanan berhasil
        # dicatat" hanya relevan utk agent penjualan — dipakai utk cs_agent
        # membuat admin menyangka pesan salah route ke bot pulsa.
        if response.text:
            bot_reply = response.text
        elif agent_id == "cs_agent":
            bot_reply = "Maaf Kak, ada kendala memproses permintaanmu. Coba kirim ulang pesannya ya."
        else:
            bot_reply = "Pesanan berhasil dicatat ke sistem."

        # Log pemakaian token balasan ini (menu "AI Usage"): akumulasi
        # metadata usage SELURUH round (teks + panggilan tool) dari SDK
        # google-genai + estimasi biaya IDR. Best-effort — gagal logging
        # tidak boleh mempengaruhi balasan.
        log_ai_usage(
            agent_id=agent_id,
            platform_id=user.platform_id,
            model_name=model_name,
            input_tokens=prompt_tokens,
            output_tokens=completion_tokens,
        )
    except Exception as e:
        print(f"[WEBHOOK] Gagal memproses AI ({agent_id}): {e}")
        bot_reply = f"Maaf, terjadi kendala pada layanan: {e}"

    # CS Agent: balasan wajib JSON terstruktur (intent/extracted_data/
    # reply_message/confidence). JSON mentah TIDAK diteruskan ke user —
    # hanya reply_message yang dikirim; intent TOXIC dialihkan ke
    # 3-Strike Rule dan alur normal dihentikan. Bukan JSON valid (mis.
    # instans masih memakai prompt versi lama) -> teks mentah dipakai.
    if agent_id == "cs_agent":
        structured = _parse_structured_reply(bot_reply)
        if structured:
            intent = str(structured.get("intent") or "").strip().upper()
            if intent == "TOXIC":
                _handle_toxic_strikes(agent_id, user, user_text, model_name,
                                      reply_target=reply_target,
                                      waha_session=waha_session)
                return
            reply_message = structured.get("reply_message")
            if isinstance(reply_message, str) and reply_message.strip():
                bot_reply = reply_message.strip()
            else:
                # JSON valid tapi reply_message kosong — JANGAN kirim JSON
                # mentah: selamatkan via regex, terakhir pesan generik.
                print(f"[WEBHOOK:{agent_id}] JSON valid tapi reply_message "
                      f"kosong (intent={intent or '-'}) — fallback regex.")
                bot_reply = (_extract_reply_message_fallback(bot_reply)
                             or "Maaf Kak, ada kendala memproses permintaanmu. "
                                "Coba kirim ulang pesannya ya.")
        else:
            # Parse total gagal — anti-bocor-JSON: selamatkan reply_message
            # via regex; bila teks tampak JSON tapi tak terselamatkan, ganti
            # pesan generik. Hanya teks NON-JSON (degradasi prompt lama)
            # yang diteruskan apa adanya.
            salvaged = _extract_reply_message_fallback(bot_reply or "")
            if salvaged and salvaged.strip():
                print(f"[WEBHOOK:{agent_id}] JSON gagal diparse — "
                      f"reply_message diselamatkan via regex.")
                bot_reply = salvaged.strip()
            elif (bot_reply or "").lstrip().startswith("{"):
                print(f"[WEBHOOK:{agent_id}] Balasan mirip JSON tak terparse "
                      f"& tak terselamatkan — diganti pesan generik.")
                bot_reply = ("Maaf Kak, ada kendala memproses permintaanmu. "
                             "Coba kirim ulang pesannya ya.")

    # GUARDRAIL v9 — anti-klaim sukses palsu unreg (instruksi PROMPT.md).
    # Model hanya boleh mengatakan layanan dinonaktifkan/dihentikan bila
    # unsubscribe_service benar-benar tereksekusi di backend DAN DCB API
    # membalik sukses. Menutup dua mode kegagalan yang dilaporkan: tool
    # tak pernah dipanggil, atau error API diabaikan model.
    if agent_id == "cs_agent" and not unreg_succeeded \
            and UNREG_SUCCESS_CLAIM_RE.search(bot_reply or ""):
        print(f"[WEBHOOK:{agent_id}] Klaim sukses unreg DITOLAK guardrail "
              f"(unsubscribe_service tidak pernah sukses di turn ini) — "
              f"balasan ditimpa pesan jujur.")
        bot_reply = (
            "Maaf Kak, proses penonaktifan layanannya belum berhasil "
            "diselesaikan di sistem kami. 🙏 Coba konfirmasi ulang ya biar "
            "aku proses lagi, atau coba cara mandiri: balas SMS dari 99790 "
            "dengan mengetik UNREG [KODE_LAYANAN]."
        )

    # 3-Strike Rule (fallback regex): AI menandai bahasa toxic lewat
    # {"intent": "toxic"} pada teks balasan. JSON mentah TIDAK diteruskan
    # ke user — ganti dengan peringatan/blokir, lalu hentikan alur normal
    # (tidak ada balasan AI & tidak kirim gambar).
    if TOXIC_INTENT_RE.search(bot_reply or ""):
        _handle_toxic_strikes(agent_id, user, user_text, model_name,
                              reply_target=reply_target,
                              waha_session=waha_session)
        return

    # "Postman": parse tag [GAMBAR: x] — teks dikirim bersih tanpa tag,
    # lalu file gambarnya dikirim sesuai channel. Tag [JEDA] (bubble ganda
    # unreg cs_agent) ikut dibersihkan: balasan dipecah jadi beberapa
    # bubble yang dikirim berjeda — kesan CS asli sedang memproses.
    clean_reply, image_files = _extract_image_tags(bot_reply)
    message_parts = _split_reply_bubbles(clean_reply, agent_id)

    save_chat_history(
        user_id=user.id,
        agent_id=agent_id,
        model_name=model_name,
        user_input=user_text,
        bot_output="\n".join(message_parts),
    )

    if user.channel == CHANNEL_WHATSAPP:
        target = reply_target or _waha_chat_id(user)
        for i, part in enumerate(message_parts):
            if i > 0:
                time.sleep(CS_REPLY_BUBBLE_DELAY_SECONDS)
            # Markdown -> format native WhatsApp sebelum sendText (lihat
            # _format_whatsapp_text) supaya balasan tidak tampil berantakan.
            _send_waha_text(target, _format_whatsapp_text(part),
                            session=waha_session)
        for filename in image_files:
            _send_waha_file(target, BOT_IMAGES_DIR / filename, session=waha_session)
    else:
        for i, part in enumerate(message_parts):
            if i > 0:
                time.sleep(CS_REPLY_BUBBLE_DELAY_SECONDS)
            _send_telegram_text(bot_token, user.platform_id, part)
        for filename in image_files:
            _send_telegram_photo(bot_token, user.platform_id, BOT_IMAGES_DIR / filename)


def _emit_new_incoming_message(user: User, platform: str, agent_id: str,
                               snippet: str, session_id: int = None,
                               unread_count: int = 0) -> None:
    """Emit 'new_incoming_message' ke seluruh Admin Panel yang terhubung.

    Dipanggil kedua webhook (Telegram & WhatsApp) begitu pesan pelanggan
    diterima — SEBELUM AI diproses — supaya admin langsung mendengar
    notifikasi dan UI Riwayat Chat terupdate real-time. Payload:
    user_id (id DB, cocok dgn data-user-id kartu sidebar), name,
    platform ('whatsapp'/'telegram'), agent_id, message_snippet, timestamp,
    session_id + unread_count terbaru (badge belum dibaca di sidebar).
    Best-effort: kegagalan emit tidak boleh menggagalkan webhook.
    """
    try:
        socketio.emit("new_incoming_message", {
            "user_id": user.id,
            "name": (user.full_name or user.username or f"User {user.platform_id}"),
            "platform": platform,
            "agent_id": agent_id,
            "message_snippet": (snippet or "")[:120],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "unread_count": unread_count,
        })
    except Exception as e:
        print(f"[SOCKET.IO] Gagal emit new_incoming_message: {e}")


@app.route("/webhook/<agent_id>", methods=["POST"])
def telegram_webhook(agent_id: str):
    """Penerima update Telegram + otak AI (port reply() bot.py ke Flask).

    Alur: ekstrak data -> pra-cek (agent aktif? manual mode?) -> proses
    Gemini -> simpan riwayat -> kirim balasan. SELALU balas 200 agar
    Telegram tidak mengulang update yang sama.
    """
    payload = request.get_json(silent=True) or {}
    message = payload.get("message") or payload.get("edited_message") or {}

    user_text = (message.get("text") or message.get("caption") or "").strip()
    user = message.get("from") or {}
    user_id = str((message.get("chat") or {}).get("id") or user.get("id") or "")
    full_name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or None
    username = user.get("username")

    # Pra-cek 0 (3-Strike Rule): user yang sudah DIBLOKIR diabaikan total —
    # balas 200 OK tanpa pesan apa pun (agar Telegram tidak mengulang update),
    # tanpa mengunduh foto dan tanpa memanggil AI.
    if user_id and is_user_blocked(user_id):
        print(f"[WEBHOOK:{agent_id}] {user_id} diblokir -> update diabaikan (gatekeeper).")
        return jsonify({"status": "ok"}), 200

    # Multimodal masuk: foto user -> unduh bytes-nya untuk diberikan ke AI.
    # Array `photo` berisi beberapa ukuran; elemen TERAKHIR = resolusi tertinggi.
    image_bytes = None
    photo_sizes = message.get("photo") or []
    if photo_sizes and user_id:
        file_id = photo_sizes[-1].get("file_id")
        bot_token = get_agent_telegram_token(agent_id)
        image_bytes = _download_telegram_photo(bot_token, file_id)
        if not user_text:  # foto tanpa caption -> beri prompt default utk AI
            user_text = "Pengguna mengirim gambar tanpa keterangan. Balas dengan ramah sesuai isi gambar dan konteks percakapan."

    print(f"[WEBHOOK:{agent_id}] update_id={payload.get('update_id')} "
          f"dari={full_name or '?'} (chat {user_id or '?'}): "
          f"{user_text or '(tanpa teks)'}{'' if not image_bytes else ' [+gambar]'}")

    # Bukan pesan teks/foto biasa (stiker, callback button, dsb) -> abaikan
    if not user_id or (not user_text and not image_bytes):
        return jsonify({"status": "ok"}), 200

    # Pra-cek 1: agent dimatikan superadmin -> balas pesan offline, tanpa AI
    if not is_agent_active(agent_id):
        print(f"[WEBHOOK:{agent_id}] agent non-aktif -> pesan offline.")
        token = get_agent_telegram_token(agent_id)
        if token:
            _send_telegram_text(token, user_id, WEBHOOK_OFFLINE_MESSAGE)
        return jsonify({"status": "ok"}), 200

    # Pra-cek 2: Human Takeover -> AI diam total, admin yang membalas manual
    if is_user_in_manual_mode(user_id):
        print(f"[WEBHOOK:{agent_id}] {user_id} dalam manual mode -> AI diabaikan.")
        return jsonify({"status": "ok"}), 200

    # Pastikan user tercatat (identitas universal: users.id dipakai FK
    # chat_histories & orders), lalu proses otak AI lewat helper bersama.
    user = get_or_create_user(telegram_id=user_id, full_name=full_name, username=username)
    if user is None:
        # Gagal menyimpan user (mis. DB bermasalah): hentikan tanpa crash —
        # Telegram tetap menerima 200 dan tidak mengulang update ini.
        print(f"[WEBHOOK:{agent_id}] Gagal mencatat user {user_id} — update dilewati.")
        return jsonify({"status": "ok"}), 200

    # Badge belum-dibaca admin manusia: pesan pelanggan selalu menaikkan
    # unread_count sesi (balasan AI/admin tidak — lihat register_incoming_message).
    session_id, unread_count = register_incoming_message(user.id, agent_id)
    # Notifikasi real-time ke Admin Panel (suara/push/UI) — dikirim segera,
    # tidak menunggu proses AI selesai.
    _emit_new_incoming_message(user, "telegram", agent_id, user_text,
                               session_id=session_id, unread_count=unread_count)

    # Otak AI: proses, simpan riwayat, kirim balasan (semua di helper)
    _process_agent_message(agent_id, user, user_text, image_bytes=image_bytes)

    return jsonify({"status": "ok"}), 200


# =====================================================================
# WHATSAPP WEBHOOK (WAHA) — penerima update dari sesi WhatsApp.
# WAHA mengirim event ke /webhook/whatsapp; alurpra-cek & otak AI
# IDENTIK dengan webhook Telegram (gatekeeper blokir, agent aktif,
# manual mode, 3-Strike Rule), hanya jalur masuk/keluar yang berbeda.
# Selalu balas 200 agar WAHA tidak mengulang update yang sama.
# =====================================================================
@app.route("/webhook/whatsapp", methods=["POST"])
def whatsapp_webhook():
    """Penerima update WAHA + DYNAMIC ROUTER sesi -> agent.

    Bentuk payload khas WAHA:
        {"event": "message", "session": "cs_agent_dev_1a2b3c4d",
         "payload": [{"id": "...", "from": "62812...@c.us", "fromMe": false,
                      "hasMedia": false, "body": "halo",
                      "sender": {"id": "...", "pushname": "Nama"}}]}

    Routing: nama `session` dipetakan ke agent pemiliknya lewat tabel
    agent_waha_sessions (dibuat lewat "Generate QR WA") — BUKAN lagi env.
    Sesi yang tidak terdaftar di-fallback default ke cs_agent (sementara,
    lihat _resolve_waha_session_agent). Balasan AI dikirim atas nama sesi
    asal pesan (nomor pengirim konsisten), dan chat_histories tercatat
    atas agent hasil routing.
    """
    payload = request.get_json(silent=True) or {}

    # Hanya event 'message' yang diproses (abaikan ack, presence, dsb.)
    event = payload.get("event") or "message"
    if event != "message":
        return jsonify({"status": "ok"}), 200

    # --- DYNAMIC ROUTING: sesi asal pesan -> agent pemiliknya ---
    session_name = (payload.get("session") or "").strip()
    agent_cfg = _resolve_waha_session_agent(session_name)
    if agent_cfg is None:
        print(f"[WEBHOOK:whatsapp] Sesi '{session_name or '(tanpa nama)'}' "
              f"tidak bisa di-rute (agent cs_agent tidak ada di DB) — pesan dibuang.")
        return jsonify({"status": "ok"}), 200
    agent_id = agent_cfg.agent_id

    messages = payload.get("payload") or []
    if isinstance(messages, dict):  # beberapa setup WAHA mengirim objek tunggal
        messages = [messages]

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("fromMe"):
            # fromMe = pesan keluaran sesi bot sendiri -> jangan diproses
            continue

        raw_from = (msg.get("from") or "").strip()

        # Lewati chat grup (@g.us) & broadcast/status (@broadcast) — bot hanya
        # melayani chat pribadi 1-on-1; identitas grup bukan nomor telepon.
        if raw_from.endswith("@g.us") or raw_from.endswith("@broadcast"):
            continue

        ident = parse_waha_sender(raw_from)
        platform_id = ident["platform_id"]
        sender = msg.get("sender") or {}
        full_name = (
            sender.get("pushname") or sender.get("verifiedName")
            or sender.get("shortName") or None
        )
        user_text = (msg.get("body") or "").strip()

        print(f"[WEBHOOK:whatsapp/{agent_id}] dari={full_name or '?'} "
              f"({raw_from or '?'}): {user_text[:80] or '(tanpa teks)'}")

        if not platform_id or (not user_text and not msg.get("hasMedia")):
            continue

        # Pra-cek 0 (3-Strike Rule): user diblokir diabaikan total —
        # gatekeeper yang sama persis dengan webhook Telegram.
        if is_user_blocked(platform_id, CHANNEL_WHATSAPP):
            print(f"[WEBHOOK:whatsapp/{agent_id}] {platform_id} diblokir -> update diabaikan (gatekeeper).")
            continue

        # Media (gambar/screenshot SMS 99790) -> diunduh lalu diteruskan ke
        # Gemini multimodal agar OCR bisa mengambil service_code + pin.
        # Gagal unduh -> tetap diproses dengan teks/caption saja.
        image_bytes = None
        if msg.get("hasMedia"):
            image_bytes = _download_waha_media(msg)
            if image_bytes:
                print(f"[WEBHOOK:whatsapp/{agent_id}] Gambar dari {raw_from} "
                      f"terunduh ({len(image_bytes) // 1024} KB) — diteruskan "
                      f"ke AI multimodal.")
            else:
                print(f"[WEBHOOK:whatsapp/{agent_id}] Media dari {raw_from} "
                      f"tidak terunduh — diproses tanpa gambar.")

        if not user_text and image_bytes is None:
            continue

        # Pra-cek 1: agent hasil routing dimatikan superadmin -> pesan offline
        if not is_agent_active(agent_id):
            print(f"[WEBHOOK:whatsapp/{agent_id}] agent non-aktif -> pesan offline.")
            _send_waha_text(raw_from, WEBHOOK_OFFLINE_MESSAGE, session=session_name)
            continue

        # Pra-cek 2: Human Takeover -> AI diam, admin membalas manual
        if is_user_in_manual_mode(platform_id, CHANNEL_WHATSAPP):
            print(f"[WEBHOOK:whatsapp/{agent_id}] {platform_id} dalam manual mode -> AI diabaikan.")
            continue

        # Catat/ambil user lalu proses otak AI milik agent hasil routing;
        # balasan dikirim ke alamat mentah 'from' agar WAHA membalas ke chat
        # yang benar (@c.us/@lid), atas nama sesi yang menerima pesan.
        user = get_or_create_user(
            full_name=full_name,
            channel=ident["channel"],
            platform_id=platform_id,
            whatsapp_lid=ident["whatsapp_lid"],
        )
        if user is None:
            print(f"[WEBHOOK:whatsapp/{agent_id}] Gagal mencatat user {platform_id} — update dilewati.")
            continue
        # Resolve LID -> nomor WA asli (kolom username) sekali di awal;
        # best-effort, tidak menggagalkan balasan bila WAHA bermasalah.
        _resolve_wa_number(user, session_name)
        # Badge belum-dibaca admin manusia + notifikasi real-time ke Admin
        # Panel — segera saat pesan diterima.
        session_id, unread_count = register_incoming_message(user.id, agent_id)
        _emit_new_incoming_message(user, "whatsapp", agent_id, user_text,
                                   session_id=session_id, unread_count=unread_count)
        _process_agent_message(agent_id, user, user_text,
                               image_bytes=image_bytes,
                               reply_target=raw_from, waha_session=session_name)

    return jsonify({"status": "ok"}), 200


def register_telegram_webhook(agent_id: str, bot_token: str) -> bool:
    """Daftarkan URL webhook publik ke Telegram untuk bot milik agent.

    Memanggil setWebhook sehingga update pengguna dikirim Flask ke
    /webhook/<agent_id> (bukan di-polling bot.py lagi). Best-effort:
    mengembalikan True/False dan TIDAK melempar exception — kegagalan
    registrasi tidak boleh menggagalkan penyimpanan konfigurasi.
    """
    if not bot_token:
        print(f"[WEBHOOK] {agent_id}: token kosong, registrasi dilewati.")
        return False

    webhook_url = f"{PUBLIC_BASE_URL}/webhook/{agent_id}"
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/setWebhook",
            json={"url": webhook_url},
            timeout=15,
        )
        result = resp.json()
        if result.get("ok"):
            print(f"[WEBHOOK] Berhasil didaftarkan: {agent_id} -> {webhook_url}")
            return True
        print(f"[WEBHOOK] GAGAL mendaftarkan {agent_id}: "
              f"{result.get('description', 'tidak diketahui')}")
        return False
    except requests.RequestException as e:
        print(f"[WEBHOOK] Gagal menghubungi Telegram untuk {agent_id}: {e}")
        return False


def register_all_webhooks_at_startup() -> None:
    """Daftarkan ulang webhook SEMUA agent yang punya token saat aplikasi start.

    Tanpa ini, Telegram terus menunjuk URL lama (mis. tunnel ngrok yang sudah
    mati) setelah PUBLIC_BASE_URL berubah, karena setWebhook sebelumnya hanya
    terpicu lewat simpan form di Admin Panel. Best-effort: kegagalan satu
    agent tidak menggagalkan agent lain maupun start aplikasi.
    """
    db = SessionLocal()
    try:
        agents = db.query(AgentConfig).all()
    except Exception as e:
        print(f"[STARTUP] Gagal mengambil daftar agent — auto-registrasi webhook dilewati: {e}")
        return
    finally:
        db.close()

    registered = 0
    for cfg in agents:
        if cfg.telegram_token and register_telegram_webhook(cfg.agent_id, cfg.telegram_token):
            registered += 1
    print(f"[STARTUP] Auto-registrasi webhook: {registered}/{len(agents)} "
          f"agent terdaftar ke {PUBLIC_BASE_URL}.")


def backfill_wa_identities() -> None:
    """Resolve identitas WA user LAMA saat aplikasi start (backfill).

    Instruksi PROMPT.md (resolveLid): kolom username diisi nomor WA asli
    hasil resolve LID. User yang terlanjur tercatat SEBELUM fitur ini ada
    tidak akan pernah ter-resolve bila hanya mengandalkan pesan masuk
    berikutnya — maka saat start semua user WhatsApp yang username-nya
    masih kosong diproses sekali lewat _resolve_wa_number (idempoten:
    baris yang sudah lengkap dilewati otomatis). Best-effort: kegagalan
    satu user tidak menggagalkan user lain maupun start aplikasi.
    """
    db = SessionLocal()
    try:
        pending = (
            db.query(User)
            .filter(
                User.channel == CHANNEL_WHATSAPP,
                func.coalesce(func.nullif(func.trim(User.username), ""), "") == "",
            )
            .limit(100)
            .all()
        )
    except Exception as e:
        print(f"[STARTUP] Gagal mengambil daftar user WA — backfill identitas dilewati: {e}")
        return
    finally:
        db.close()

    if not pending:
        print("[STARTUP] Backfill identitas WA: tidak ada user yang perlu di-resolve.")
        return
    processed = 0
    for u in pending:
        try:
            _resolve_wa_number(u)
            processed += 1
        except Exception as e:
            print(f"[STARTUP] Backfill identitas gagal utk {u.platform_id}: {e}")
    print(f"[STARTUP] Backfill identitas WA: {processed}/{len(pending)} user "
          f"diproses (hasil resolve ada di log [WAHA] di atas).")


# Dipanggil di level modul agar ikut jalan saat server start di mana pun —
# python app.py maupun gunicorn (Docker). init_db() menjalankan migrasi
# ringan yang IDEMPOTEN (kolom/constraint baru + backfill data lama), jadi
# aman dipanggil di setiap boot dan deploy tidak pernah lagi kelewat
# migrasi (penyebab IntegrityError "Gagal mencatat user" di produksi).
try:
    init_db()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] PERINGATAN: init_db/migrasi skema gagal — {_e}")

# Dipanggil di level modul agar ikut jalan saat server start di mana pun —
# python app.py maupun gunicorn (Docker). Best-effort, sama pola dengan
# ensure_toxic_rule_in_prompts() di atas.
try:
    register_all_webhooks_at_startup()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: auto-registrasi webhook gagal: {_e}")

# Backfill identitas WA lama (resolve LID -> username) — sekali di boot,
# idempoten, best-effort (lihat backfill_wa_identities di atas).
try:
    backfill_wa_identities()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: backfill identitas WA gagal: {_e}")


def ensure_default_waha_session_mapping() -> None:
    """Pastikan sesi WAHA default tercatat di agent_waha_sessions.

    Dynamic router /webhook/whatsapp murni membaca database, sedangkan
    setup lama (sesi `session_chatbot` dsb.) dibuat manual di WAHA tanpa
    baris pemetaan — tanpa seed ini bot produksi yang sudah jalan akan
    dianggap "sesi tidak dikenal" dan diam. Pemetaan dibuat ke agent
    WHATSAPP_AGENT_ID (env, peran bootstrap) hanya BILA sesi tersebut
    belum terdaftar; sesi hasil "Generate QR WA" tidak pernah tersentuh.
    Idempoten & best-effort: kegagalan DB tidak menggagalkan start.
    """
    session_name = (WAHA_SESSION or "").strip()
    if not session_name:
        return
    db = SessionLocal()
    try:
        already = db.query(AgentWahaSession).filter_by(session_name=session_name).first()
        if already is not None:
            return
        cfg = db.query(AgentConfig).filter_by(agent_id=WHATSAPP_AGENT_ID).first()
        if cfg is None:
            print(f"[STARTUP] Sesi WAHA '{session_name}' belum dipetakan: "
                  f"agent '{WHATSAPP_AGENT_ID}' tidak ditemukan di agent_configs.")
            return
        db.add(AgentWahaSession(agent_id=cfg.id, session_name=session_name))
        db.commit()
        print(f"[STARTUP] Sesi WAHA '{session_name}' dipetakan ke agent "
              f"'{WHATSAPP_AGENT_ID}' (bootstrap default routing).")
    except Exception as e:
        db.rollback()
        print(f"[STARTUP] Peringatan: gagal memetakan sesi WAHA default: {e}")
    finally:
        db.close()


# Jalankan setelah init_db() di atas (tabel agent_waha_sessions pasti ada).
try:
    ensure_default_waha_session_mapping()
except Exception as _e:  # pragma: no cover
    print(f"[STARTUP] Peringatan: seed pemetaan sesi WAHA gagal: {_e}")


# =====================================================================
# ENDPOINT: AGENTS — daftar ringkas & pembuatan agent baru (superadmin)
# Grid kartu di #agent-config memakai GET; form "Tambah Agent" memakai POST.
# =====================================================================
@app.route("/api/agents", methods=["GET"])
@admin_required
@api_endpoint
def list_agents():
    """Daftar agent: ID, nama, status aktif (TANPA token/prompt).

    admin_required (bukan superadmin): dipakai juga pemilih agent di
    Riwayat Chat yang bisa diakses role admin. Data yang tampil tidak
    sensitif; detail berisi token tetap eksklusif superadmin via
    GET /api/agent/config.

    RBAC: superadmin menerima SEMUA agent; admin hanya agent yang
    ditugaskan padanya di pivot admin_agent_access — selaras dengan
    filter halaman WhatsApp Session, agar pemilih agent di Riwayat
    Chat hanya menampilkan kartu agent miliknya."""
    db = get_db()
    assigned = _assigned_agents_for_admin(db, g.current_admin)
    if assigned is None:  # superadmin — tanpa batas
        agents = db.query(AgentConfig).order_by(AgentConfig.agent_id).all()
        empty_message = "Belum ada agent terdaftar."
    else:
        agents = sorted(assigned, key=lambda a: a.agent_id)
        empty_message = "Belum ada agent yang ditugaskan ke akun Anda."

    # Info kontak utk kartu agent: nomor WA dari sesi WAHA milik agent
    # (satu panggilan ke WAHA utk semua agent; gagal -> daftar kosong) dan
    # ID bot Telegram (bagian numerik token — bukan rahasia).
    session_names_by_cfg: dict = {}
    if agents:
        for cfg_id, session_name in (
            db.query(AgentWahaSession.agent_id, AgentWahaSession.session_name).all()
        ):
            session_names_by_cfg.setdefault(cfg_id, []).append(session_name)
    live_sessions, _ = _waha_live_sessions()

    data = []
    for a in agents:
        phones = []
        for name in session_names_by_cfg.get(a.id, []):
            me = (live_sessions.get(name) or {}).get("me") or {}
            phone = (me.get("id") or "").split("@")[0]
            if phone:
                phones.append(phone)
        token = a.telegram_token or ""
        bot_id = token.split(":", 1)[0] if token and ":" in token else None
        data.append(
            {
                "agent_id": a.agent_id,
                "name": a.name,
                "is_active": bool(a.is_active),
                "model_name": a.model_name,
                "updated_at": _iso(a.updated_at),
                "wa_phones": phones,
                "telegram_bot_id": bot_id,
            }
        )
    return ok(data=data, message=empty_message if not agents else "OK")


# =====================================================================
# ENDPOINT: AI USAGE — monitoring token & estimasi biaya LLM
# =====================================================================
@app.route("/api/ai-usage", methods=["GET"])
@superadmin_required  # biaya & token LLM = data finansial — khusus superadmin
@api_endpoint
def api_ai_usage():
    """Ringkasan pemakaian AI bulan/hari ini + log terpaginasi (10/halaman).

    Sumber data ai_usage_logs (satu baris per balasan AI webhook).
    Mendukung filter rentang tanggal tabel log via ?start_date=&end_date=
    (YYYY-MM-DD, inklusif) — ringkasan bulan berjalan tetap global."""
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    # Parse tanggal memakai helper yang sama dengan filter global dashboard
    _, start_dt, end_dt, error = _dashboard_filters()
    if error:
        return err(error, 400)
    logs, meta = get_ai_usage_logs(page=page, per_page=10, start_dt=start_dt, end_dt=end_dt)
    return ok(
        data={
            "summary": get_ai_usage_summary(),
            "logs": logs,
        },
        meta=meta,
    )


@app.route("/api/dcb-logs", methods=["GET"])
@superadmin_required  # payload log memuat PIN pelanggan — khusus superadmin
@api_endpoint
def api_dcb_logs():
    """Log audit hit API DCB (check-status/unsub) — 200 baris terbaru.

    Sumber data dcb_api_logs: satu baris per HIT HTTP nyata, termasuk
    yang gagal koneksi/timeout (http_status NULL)."""
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 200)
    except (TypeError, ValueError):
        limit = 100
    return ok(data={"logs": get_dcb_api_logs(limit=limit)})


@app.route("/api/agents", methods=["POST"])
@superadmin_required
@api_endpoint
def create_agent():
    """Buat agent brand-new dengan pengaturan AI default.

    Payload: {"agent_id": "...", "name": "...", "telegram_token": "..."}
    Logika insert didelegasikan ke create_new_agent_config (db_service)
    agar dipakai bersama bot & skrip seeding.
    """
    body = request.get_json(silent=True) or {}
    agent_id = (body.get("agent_id") or "").strip()
    name = (body.get("name") or "").strip()
    telegram_token = (body.get("telegram_token") or "").strip() or None

    if not agent_id:
        raise ValueError("Field 'agent_id' wajib diisi.")
    if len(agent_id) > 50:
        raise ValueError("agent_id maksimal 50 karakter.")

    result = create_new_agent_config(agent_id, name, telegram_token)
    if result.get("status") != "success":
        # 'failed' = validasi/duplikat -> 409/400; 'error' = DB -> 500
        if result.get("status") == "error":
            return err(result.get("message", "Gagal membuat agent."), 500)
        return err(result.get("message", "Gagal membuat agent."), 409)

    db = get_db()
    cfg = db.query(AgentConfig).filter_by(agent_id=agent_id).first()

    # Agent baru yang langsung dibawa token: daftarkan webhook-nya juga
    # (best-effort, sama seperti pada PUT /api/agent/config).
    register_telegram_webhook(agent_id, cfg.telegram_token if cfg else None)

    return ok(
        data=serialize_agent_config(cfg),
        message=result.get("message", "Agent baru berhasil dibuat."),
        code=201,
    )


# =====================================================================
# ENDPOINT: AGENT CONFIG (khusus superadmin — nav-nya disembunyikan dari admin)
# =====================================================================
@app.route("/api/agent/config", methods=["GET"])
@superadmin_required
@api_endpoint
def list_agent_configs():
    """Daftar konfigurasi agent (basis: 1 baris; kembalikan list agar aman)."""
    db = get_db()
    configs = db.query(AgentConfig).order_by(AgentConfig.agent_id).all()
    return ok(data=[serialize_agent_config(c) for c in configs])


@app.route("/api/agent/config", methods=["PUT"])
@superadmin_required
@api_endpoint
def update_agent_config():
    """Ubah konfigurasi agent (model_name, system_prompt, temperature, provider).
    Target ditentukan lewat body: `id` atau `agent_id`.
    Bila keduanya kosong dan tabel hanya berisi 1 baris, baris itulah yang diubah.
    """
    db = get_db()
    body = request.get_json(silent=True) or {}

    if body.get("id") is not None:
        cfg = db.get(AgentConfig, int(body["id"]))
    elif body.get("agent_id"):
        cfg = db.query(AgentConfig).filter_by(agent_id=str(body["agent_id"])).first()
    elif db.query(AgentConfig).count() == 1:
        cfg = db.query(AgentConfig).first()  # satu-satunya konfigurasi yang ada
    else:
        raise ValueError("Sertakan 'id' atau 'agent_id' konfigurasi yang akan diubah.")

    if cfg is None:
        return err("Konfigurasi agent tidak ditemukan.", 404)

    body = request.get_json(silent=True) or {}

    provider = (body.get("provider") or cfg.provider).strip()
    if not provider:
        raise ValueError("Provider tidak boleh kosong.")

    model_name = (body.get("model_name") or cfg.model_name).strip()
    # model_name adalah FK ke models_agent.agent_name -> pastikan terdaftar
    if not db.query(ModelAgent).filter_by(agent_name=model_name).first():
        raise ValueError(f"Model '{model_name}' tidak terdaftar di tabel models_agent.")

    try:
        temperature = float(body.get("temperature", cfg.temperature))
    except (TypeError, ValueError):
        raise ValueError("Temperature harus berupa angka.")
    if not 0 <= temperature <= 2:
        raise ValueError("Temperature harus di antara 0 dan 2.")

    # System prompt: hanya divalidasi bila memang dikirim (dukung update
    # parsial, mis. toggle is_active tanpa mengirim ulang seluruh form).
    if "system_prompt" in body:
        system_prompt = (body.get("system_prompt") or "").strip()
        if not system_prompt:
            raise ValueError("System prompt wajib diisi.")
        cfg.system_prompt = system_prompt

    cfg.provider = provider
    cfg.model_name = model_name
    cfg.temperature = temperature

    # Kolom baru (opsional pada payload): hanya diubah bila dikirim eksplisit
    if "name" in body:
        cfg.name = (body.get("name") or "").strip() or None
    if "telegram_token" in body:
        cfg.telegram_token = (body.get("telegram_token") or "").strip() or None
    if "is_active" in body:
        cfg.is_active = bool(body["is_active"])
    # Konfigurasi DCB: pola sama — diubah hanya bila dikirim eksplisit
    # (mendukung update parsial; string kosong = menghapus nilai).
    if "dcb_base_url" in body:
        cfg.dcb_base_url = (body.get("dcb_base_url") or "").strip() or None
    if "dcb_auth_username" in body:
        cfg.dcb_auth_username = (body.get("dcb_auth_username") or "").strip() or None
    if "dcb_auth_password" in body:
        cfg.dcb_auth_password = (body.get("dcb_auth_password") or "").strip() or None

    db.commit()

    # Auto-registrasi webhook: begitu token tersimpan, URL publik langsung
    # didaftarkan ke Telegram (best-effort — gagal daftar tak menggagalkan
    # penyimpanan konfigurasi di atas).
    register_telegram_webhook(cfg.agent_id, cfg.telegram_token)

    return ok(data=serialize_agent_config(cfg), message="Konfigurasi agent berhasil disimpan.")


@app.route("/api/agent/models", methods=["GET"])
@superadmin_required
@api_endpoint
def list_agent_models():
    """Daftar nama model dari tabel models_agent (untuk dropdown form)."""
    db = get_db()
    models = db.query(ModelAgent).order_by(ModelAgent.agent_name).all()
    return ok(data=[{"id_agent": m.id_agent, "agent_name": m.agent_name} for m in models])


# =====================================================================
# ENDPOINT: KNOWLEDGE BASE (RAG) — upload PDF -> chunk -> embedding
# Pipeline: baca file ke memori (io.BytesIO) -> catat Document ->
# ekstrak teks (PyPDF2) -> potong jadi chunk (overlap utk konteks) ->
# embedding Gemini -> simpan chunk + vektor ke rag_documents.
# Superadmin-only: mengubah "otak" bot.
# Catatan: PDF diproses SEPENUHNYA in-memory (tanpa file fisik) agar
# aman utk container ephemeral (Docker/Render/Railway).
# =====================================================================
def _chunk_text(text: str, size: int = 1000, overlap: int = 100) -> list:
    """Potong teks jadi chunk ~`size` karakter dengan tumpang-tindih
    `overlap` karakter agar konteks antar-paragraf tidak terputus."""
    text = " ".join(text.split())  # rapikan whitespace hasil ekstraksi PDF
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = end - overlap
    return [c for c in chunks if c]


@app.route("/api/knowledge-base/upload", methods=["POST"])
@superadmin_required
@api_endpoint
def upload_knowledge_base():
    """Terima PDF, proses seluruh pipeline RAG, dan simpan hasilnya.

    Atomik: Document & chunk di-commit SEKALIGUS di akhir — bila ekstraksi
    atau embedding gagal, seluruh perubahan DB di-rollback.
    PDF dibaca langsung ke memori (io.BytesIO): tidak ada file yang
    ditulis ke disk, jadi tidak ada file fisik yang perlu dibersihkan.
    """
    db = get_db()
    file = request.files.get("file")

    # 1. Validasi berkas
    if file is None or not file.filename:
        raise ValueError("File PDF wajib diunggah (field 'file').")
    original_name = file.filename
    if not original_name.lower().endswith(".pdf"):
        raise ValueError("Hanya file PDF yang didukung.")

    # 1b. Kepemilikan dokumen (multi-agent dinamis): field 'agent_id' opsional.
    #     Diisi -> dokumen privat agent tsb (RAG hanya menyuntikkannya ke
    #     agent itu); kosong -> dokumen bersama (terlihat semua agent).
    owner_agent_id = (request.form.get("agent_id") or "").strip() or None
    if owner_agent_id:
        owner_exists = (
            db.query(AgentConfig.agent_id)
            .filter(AgentConfig.agent_id == owner_agent_id)
            .first()
        )
        if not owner_exists:
            raise ValueError(
                f"Agent '{owner_agent_id}' tidak ditemukan di agent_configs."
            )

    # 2. Baca seluruh stream ke memori (pengganti file.save ke disk)
    raw_bytes = file.read()
    pdf_stream = io.BytesIO(raw_bytes)

    # 3. Catat metadata dokumen (flush -> id tersedia utk FK, commit menyusul).
    #    file_path hanya penanda — tidak ada lagi penyimpanan fisik.
    document = Document(
        file_name=original_name,
        size=len(raw_bytes),
        file_path="in-memory",
        agent_id=owner_agent_id,
    )
    db.add(document)
    db.flush()
    document_id = document.id

    try:
        # 4. Ekstrak teks dari seluruh halaman PDF (langsung dari memori)
        reader = PyPDF2.PdfReader(pdf_stream)
        raw_text = "\n".join((page.extract_text() or "") for page in reader.pages)
        if not raw_text.strip():
            raise ValueError(
                "PDF tidak berisi teks yang bisa diekstrak (kemungkinan hasil scan/gambar)."
            )

        # 5. Chunking (±1000 karakter, overlap 100)
        chunks = _chunk_text(raw_text, size=1000, overlap=100)

        # 6. Embedding Gemini — batch: satu panggilan untuk semua chunk.
        # Model: gemini-embedding-001 (text-embedding-004 sudah tak tersedia
        # utk API key ini); output dibuat 768-dim agar cocok Vector(768).
        from google.genai import types
        result = _get_gemini_client().models.embed_content(
            model="gemini-embedding-001",
            contents=chunks,
            config=types.EmbedContentConfig(output_dimensionality=768),
        )
        vectors = [item.values for item in result.embeddings]

        # 7. Simpan chunk + vektor embedding
        for chunk_text, vector in zip(chunks, vectors):
            db.add(RagDocument(
                document_id=document_id,
                chunk_text=chunk_text,
                embedding=vector,
            ))

        db.commit()
    except ValueError:
        # Kesalahan validasi (PDF tanpa teks) -> rapikan lalu 400
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return err(f"Gagal memproses dokumen: {e}", 500)

    return ok(
        data={
            "document_id": document_id,
            "file_name": document.file_name,
            "size_bytes": document.size,
            "file_path": document.file_path,
            "agent_id": document.agent_id,
            "total_chunks": len(chunks),
        },
        message=f"Dokumen '{document.file_name}' berhasil diproses ({len(chunks)} chunk).",
        code=200,
    )


# =====================================================================
# ENDPOINT: KNOWLEDGE BASE (list & delete dokumen)
# =====================================================================
def _fmt_readable(dt):
    """Ubah datetime jadi string yang mudah dibaca, cth: '13 Sep 2026 14:30'."""
    return dt.strftime("%d %b %Y %H:%M") if dt else None


@app.route("/api/knowledge-base", methods=["GET"])
@superadmin_required  # menu Knowledge Base hanya untuk superadmin (RBAC)
@api_endpoint
def list_knowledge_base():
    """Daftar semua dokumen yang pernah diunggah, terbaru dulu.

    Disertakan pemiliknya (agent_id + nama tampilan agent) — NULL berarti
    dokumen bersama yang tersuntik ke semua agent.
    """
    db = get_db()
    documents, meta = paginate(
        db.query(Document, AgentConfig.name)
        .outerjoin(AgentConfig, AgentConfig.agent_id == Document.agent_id)
        .order_by(Document.upload_at.desc()),
        default_per_page=10,
    )
    return ok(
        data=[
            {
                "id": d.id,
                "file_name": d.file_name,
                "size": d.size,
                "upload_at": _fmt_readable(d.upload_at),
                "agent_id": d.agent_id,
                "agent_name": agent_name,
            }
            for d, agent_name in documents
        ],
        meta=meta,
    )


@app.route("/api/knowledge-base/<int:doc_id>", methods=["DELETE"])
@superadmin_required  # konsisten dgn upload: mengubah "otak" bot
@api_endpoint
def delete_knowledge_base(doc_id: int):
    """Hapus dokumen dari database (chunk ikut terhapus via cascade).

    Tidak ada file fisik yang perlu dibersihkan — PDF diproses in-memory.
    """
    db = get_db()
    document = db.get(Document, doc_id)
    if document is None:
        return err("Dokumen tidak ditemukan.", 404)

    # Snapshot data dulu: setelah delete+commit objek expired & tak bisa diakses
    file_name = document.file_name
    total_chunks = len(document.chunks)

    db.delete(document)  # cascade "all, delete-orphan" otomatis menghapus chunk
    db.commit()

    return ok(message=f"Dokumen '{file_name}' beserta {total_chunks} chunk berhasil dihapus.")


# =====================================================================
# ENDPOINT: WAHA SESSION MONITORING (proxy status sesi WhatsApp)
# =====================================================================
def _assigned_agents_for_admin(db, admin) -> list | None:
    """Agent yang ditugaskan ke admin ini; None = superadmin (tanpa batas).

    Sumber: pivot admin_agent_access -> agent_configs (0..1 baris utk admin).
    """
    if admin.role == AdminRole.SUPERADMIN:
        return None
    return (
        db.query(AgentConfig)
        .join(AdminAgentAccess, AdminAgentAccess.agent_id == AgentConfig.agent_id)
        .filter(AdminAgentAccess.admin_id == admin.id)
        .all()
    )


def _allowed_waha_sessions_for_admin(db, admin) -> set | None:
    """Session_name yang boleh dilihat admin ini; None = tanpa batas.

    superadmin -> None (semua sesi). admin -> session_name milik agent
    yang ditugaskan padanya (agent_waha_sessions pemetaan agent -> sesi).
    """
    if admin.role == AdminRole.SUPERADMIN:
        return None
    agents = _assigned_agents_for_admin(db, admin)
    if not agents:
        return set()
    rows = (
        db.query(AgentWahaSession.session_name)
        .filter(AgentWahaSession.agent_id.in_([a.id for a in agents]))
        .all()
    )
    return {r[0] for r in rows}


@app.route("/api/waha/sessions", methods=["GET"])
@admin_required  # superadmin = semua sesi; admin = hanya sesi agent-nya
@api_endpoint
def list_waha_sessions():
    """Proxy daftar sesi WhatsApp dari server WAHA untuk menu monitoring.

    RBAC: role superadmin menerima SEMUA sesi; role admin hanya sesi yang
    terikat agent pada pivot admin_agent_access (tanpa penugasan -> daftar
    kosong berikut penjelasan). Bila WAHA mati/tak terjangkau, jangan crash
    — kembalikan daftar kosong dengan pesan agar UI tetap tampil.
    """
    db = get_db()
    allowed = _allowed_waha_sessions_for_admin(db, g.current_admin)
    assigned_agents = _assigned_agents_for_admin(db, g.current_admin)
    if assigned_agents is not None and not assigned_agents:
        return ok(
            data=[],
            message="Belum ada agent yang ditugaskan ke akun Anda.",
        )

    try:
        resp = requests.get(
            f"{WAHA_BASE_URL}/api/sessions",
            headers=_waha_headers(),
            timeout=10,
        )
        if resp.status_code >= 400:
            return ok(data=[], message=f"WAHA menolak permintaan (HTTP {resp.status_code}).")
        raw = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"[WAHA] Gagal mengambil daftar sesi: {e}")
        return ok(data=[], message="WAHA server unreachable")

    # Identitas WA: nomor ada di me.id ('62xxx@c.us'), nama tampilan di pushName
    sessions = []
    for s in raw if isinstance(raw, list) else []:
        me = s.get("me") or {}
        raw_id = me.get("id") or ""
        sessions.append({
            "name": s.get("name"),
            "status": s.get("status"),
            "phone": raw_id.split("@")[0] if raw_id else None,
            "push_name": me.get("pushName"),
        })

    # RBAC admin: sesukan daftar ke sesi milik agent yang ditugaskan.
    # UX: bila agent penugasannya belum punya sesi WAHA sama sekali, JANGAN
    # tampilkan keadaan kosong — kirim SATU kartu placeholder (nama agent,
    # belum terhubung) berisi agent_id agar tombol Scan QR bisa mem-bootstrap
    # sesi barunya lewat POST /api/agent/<agent_id>/waha/start.
    if allowed is not None:
        sessions = [s for s in sessions if s.get("name") in allowed]
        if not sessions:
            agent = assigned_agents[0]
            sessions = [{
                "name": agent.name or agent.agent_id,
                "status": None,
                "phone": None,
                "push_name": None,
                "placeholder": True,
                "agent_id": agent.agent_id,
            }]

    return ok(data=sessions)


# =====================================================================
# ENDPOINT: WAHA MULTI-DEVICE PER AGENT
# Satu agent boleh terhubung ke beberapa nomor WhatsApp sekaligus.
# Sesi yang dibuat dari Admin Panel dicatat di agent_waha_sessions;
# status live (WORKING/SCAN_QR/...) selalu diambil langsung dari WAHA.
# Semua endpoint superadmin-only karena mengubah "jalur" agent.
# =====================================================================

# Nama sesi WAHA dibatasi karakter aman (dipakai di path URL API WAHA).
WAHA_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _waha_live_sessions() -> tuple:
    """Ambil peta status live sesi dari WAHA -> ({nama: sesi}, pesan_error).

    Peta kosong + pesan diembalikan (bukan exception) bila WAHA mati,
    agar pemanggil tetap bisa menampilkan data database yang tersimpan.
    """
    try:
        resp = requests.get(
            f"{WAHA_BASE_URL}/api/sessions",
            headers=_waha_headers(),
            timeout=10,
        )
        if resp.status_code >= 400:
            return {}, f"WAHA menolak permintaan (HTTP {resp.status_code})."
        raw = resp.json()
        if not isinstance(raw, list):
            return {}, "Respon WAHA tidak dikenal."
        return {s.get("name"): s for s in raw if isinstance(s, dict)}, None
    except (requests.RequestException, ValueError) as e:
        print(f"[WAHA] Gagal mengambil status sesi: {e}")
        return {}, "WAHA server unreachable"


@app.route("/api/agent/<agent_id>/waha/sessions", methods=["GET"])
@superadmin_required
@api_endpoint
def list_agent_waha_sessions(agent_id: str):
    """Daftar perangkat WhatsApp milik satu agent (DB + status live WAHA).

    Gabungan: baris tercatat di agent_waha_sessions dilengkapi status
    real-time dari WAHA (status/phone/push_name). Sesi yang belum ada
    di WAHA (belum pernah start / sudah dihapus manual) tetap tampil
    dengan status null agar admin tahu harus membersihkannya.
    """
    db = get_db()
    cfg = db.query(AgentConfig).filter_by(agent_id=agent_id).first()
    if cfg is None:
        return err("Agent tidak ditemukan.", 404)

    rows = (
        db.query(AgentWahaSession)
        .filter_by(agent_id=cfg.id)
        .order_by(AgentWahaSession.created_at.desc())
        .all()
    )

    live, warning = _waha_live_sessions()

    data = []
    for r in rows:
        s = live.get(r.session_name) or {}
        me = s.get("me") or {}
        raw_id = me.get("id") or ""
        data.append({
            "session_name": r.session_name,
            "created_at": _iso(r.created_at),
            "status": s.get("status"),  # null = tidak ditemukan di WAHA
            "phone": raw_id.split("@")[0] if raw_id else None,
            "push_name": me.get("pushName"),
        })
    return ok(data=data, message=warning or "OK")


@app.route("/api/agent/<agent_id>/waha/start", methods=["POST"])
@admin_required  # superadmin bebas; admin hanya utk agent penugasannya
@api_endpoint
def start_agent_waha_session(agent_id: str):
    """Mulai sesi WAHA baru untuk agent (langkah pertama "Generate QR WA").

    1. Bentuk nama sesi unik {agent_id}_dev_{uuid8} (karakter divalidasi).
    2. POST /api/sessions/start ke WAHA -> sesi menunggu scan QR.
    3. Catat ke agent_waha_sessions agar statusnya bisa dipantau/dihapus.
    4. Daftarkan webhook level-sesi (best-effort) ke /webhook/whatsapp.
    RBAC: role admin hanya boleh bootstrap sesi utk agent yang ditugaskan
    kepadanya (kartu placeholder halaman WhatsApp Session).
    """
    db = get_db()
    assigned = _assigned_agents_for_admin(db, g.current_admin)
    if assigned is not None and all(a.agent_id != agent_id for a in assigned):
        return err("Agent ini bukan milik penugasan Anda.", 403)

    cfg = db.query(AgentConfig).filter_by(agent_id=agent_id).first()
    if cfg is None:
        return err("Agent tidak ditemukan.", 404)

    safe_agent = re.sub(r"[^A-Za-z0-9_-]", "", agent_id) or "agent"
    session_name = f"{safe_agent}_dev_{uuid.uuid4().hex[:8]}"

    try:
        resp = requests.post(
            f"{WAHA_BASE_URL}/api/sessions/start",
            headers=_waha_headers(),
            json={"name": session_name},
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"[WAHA] Gagal start sesi '{session_name}': {e}")
        return err("WAHA server unreachable — sesi tidak dibuat.", 502)
    if resp.status_code >= 400:
        print(f"[WAHA] Start sesi '{session_name}' ditolak "
              f"({resp.status_code}): {resp.text[:200]}")
        return err(f"WAHA menolak start sesi (HTTP {resp.status_code}).", 502)

    row = AgentWahaSession(agent_id=cfg.id, session_name=session_name)
    db.add(row)
    db.commit()

    # Setelah tersimpan, daftarkan webhook sesi (best-effort) supaya
    # pesan dari perangkat baru langsung sampai ke bot.
    _configure_waha_session_webhook(session_name)

    return ok(
        data={
            "session_name": session_name,
            "created_at": _iso(row.created_at),
            "status": None,
            "phone": None,
            "push_name": None,
        },
        message="Sesi WhatsApp dibuat — scan QR untuk menautkan perangkat.",
        code=201,
    )


# Waktu (epoch detik) restart sesi terakhir yang dipicu endpoint QR —
# pelindung restart-storm: polling UI menyapu endpoint QR tiap 2-3 detik,
# tanpa throttle sesi yang memang gagal boot akan di-restart tiap tick.
_waha_qr_revive_at: dict = {}
_WAHA_QR_REVIVE_COOLDOWN = 30  # detik


def _revive_waha_session_for_qr(session_name: str, waha_status: str) -> None:
    """Bangkitkan sesi WAHA yang mati (FAILED/STOPPED) agar QR terbit lagi.

    Sesi yang terlalu lama duduk menunggu scan dibunuh engine-nya — tanpa
    langkah ini tombol "Scan QR" di panel hanya menghasilkan error dan
    admin harus hapus + buat sesi baru. Restart membuat engine boot ulang:
    login masih valid -> langsung WORKING (tanpa QR), login sudah dicabut
    WhatsApp -> SCAN_QR_CODE dengan QR segar. Best-effort & di-throttle
    1x/WAHA_QR_REVIVE_COOLDOWN detik per sesi.
    """
    now = time.time()
    last = _waha_qr_revive_at.get(session_name, 0.0)
    if now - last < _WAHA_QR_REVIVE_COOLDOWN:
        return
    _waha_qr_revive_at[session_name] = now
    try:
        requests.post(
            f"{WAHA_BASE_URL}/api/sessions/{session_name}/restart",
            headers=_waha_headers(),
            timeout=30,
        )
        print(f"[WAHA] Sesi '{session_name}' mati ({waha_status}) — "
              f"di-restart otomatis dari endpoint QR.")
    except requests.RequestException as e:
        print(f"[WAHA] Gagal membangkitkan sesi '{session_name}': {e}")


@app.route("/api/waha/session/<session_name>/qr", methods=["GET"])
@admin_required  # superadmin bebas; admin hanya QR sesi milik agent-nya
@api_endpoint
def get_waha_session_qr(session_name: str):
    """Proxy QR code sesi WAHA sebagai data-URL (JSON) untuk modal UI.

    WAHA diminta `format=image` (PNG biner) lalu dikonversi menjadi
    `data:image/png;base64,...` supaya frontend cukup memakai fetch
    ber-header JWT yang sudah ada (img src murni tidak bisa membawa
    Authorization header). Sesi harus tercatat di database.
    RBAC: role admin hanya boleh QR sesi milik agent yang ditugaskan.
    """
    if not WAHA_SESSION_NAME_RE.match(session_name):
        return err("Nama sesi tidak valid.", 400)

    db = get_db()
    row = db.query(AgentWahaSession).filter_by(session_name=session_name).first()
    if row is None:
        return err("Sesi tidak ditemukan.", 404)

    allowed = _allowed_waha_sessions_for_admin(db, g.current_admin)
    if allowed is not None and session_name not in allowed:
        return err("Sesi ini bukan milik agent yang ditugaskan kepada Anda.", 403)

    # Pra-cek status via /api/sessions?all=true (cepat, in-memory di WAHA):
    # endpoint QR WAHA itu sinkron — saat sesi masih STARTING (engine sibuk
    # boot) ia bisa menggantung >10s sampai timeout, jadi QR hanya diminta
    # saat sesi benar-benar menampilkan QR (SCAN_QR_CODE). `all=true` agar
    # sesi STOPPED (tak ada di daftar live) tetap terlihat dan bisa
    # dibangkitkan. Sesi yang belum ada di daftar (baru dibuat) tetap
    # dilanjutkan ke permintaan QR di bawah.
    try:
        lst = requests.get(
            f"{WAHA_BASE_URL}/api/sessions",
            headers=_waha_headers(),
            params={"all": "true"},
            timeout=10,
        )
        live = next(
            (s for s in (lst.json() or []) if s.get("name") == session_name), None
        )
        waha_status = (live or {}).get("status")
        if waha_status == "WORKING":
            return err("Sesi sudah terhubung — QR tidak diperlukan.", 404)
        if waha_status in ("FAILED", "STOPPED"):
            # Sesi dibunuh engine karena terlalu lama menunggu scan —
            # bangkitkan otomatis; polling UI akan mendapat QR segar.
            _revive_waha_session_for_qr(session_name, waha_status)
            return err(
                f"Sesi terdeteksi {waha_status} — sedang dimulai ulang, "
                f"QR baru akan terbit beberapa detik lagi.", 404
            )
        if waha_status and waha_status != "SCAN_QR_CODE":
            return err(f"Sesi belum menampilkan QR (status: {waha_status}).", 404)
    except (requests.RequestException, ValueError):
        pass  # WAHA unreachable/rusak -> biarkan permintaan QR di bawah yg menangani

    try:
        # Route QR gaya API WAHA lama: /api/{session}/auth/qr — versi yang
        # terpasang TIDAK menyediakan /api/sessions/{name}/auth/qr.
        resp = requests.get(
            f"{WAHA_BASE_URL}/api/{session_name}/auth/qr",
            headers=_waha_headers(),
            params={"format": "image"},
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"[WAHA] Gagal mengambil QR '{session_name}': {e}")
        return err("WAHA server unreachable.", 502)

    ctype = (resp.headers.get("Content-Type") or "").lower()
    if resp.status_code < 400 and ctype.startswith("image/"):
        b64 = base64.b64encode(resp.content).decode("ascii")
        return ok(data={"qr": f"data:{ctype};base64,{b64}"})

    # Fallback WAHA versi lama: QR berupa JSON {"url": "data:image/png;base64,.."}
    # (atau "qr") alih-alih PNG biner — teruskan data-URL apa adanya.
    body = {}
    try:
        body = resp.json() or {}
    except ValueError:
        pass
    dataurl = body.get("url") or body.get("qr") or body.get("data")
    if resp.status_code < 400 and isinstance(dataurl, str) and dataurl.startswith("data:image"):
        return ok(data={"qr": dataurl})

    # Belum ada QR (sesi masih loading) atau QR kedaluwarsa — kirim
    # pesan detail dari WAHA bila ada agar polling UI menampilkannya.
    # WAHA versi baru memakai key "error" (mis. sesi macet STARTING:
    # "Session status is not as expected..."), versi lama "message".
    detail = (body.get("error") or body.get("message") or "").strip()
    if isinstance(detail, list):  # bentuk FastAPI 422: {"detail": [...]}
        detail = "; ".join(str(x) for x in detail)
    status = body.get("status")
    suffix = f" (status sesi: {status})" if status else ""
    return err(
        f"QR belum tersedia (HTTP {resp.status_code}){suffix}"
        + (f": {detail}" if detail else ".")
    , 404)


@app.route("/api/agent/<agent_id>/waha/session/<session_name>", methods=["DELETE"])
@superadmin_required
@api_endpoint
def delete_agent_waha_session(agent_id: str, session_name: str):
    """Logout & hapus perangkat WAHA milik agent (WAHA + catatan DB).

    DELETE /api/sessions/{name} di WAHA sekaligus logout nomor WA-nya.
    Sesi yang sudah tidak ada di WAHA (HTTP 404) tetap dibersihkan dari
    database; WAHA yang sama sekali tak terjangkau menggagalkan aksi
    agar catatan tidak hilang sebelum perangkat benar-benar dilogout.
    """
    if not WAHA_SESSION_NAME_RE.match(session_name):
        return err("Nama sesi tidak valid.", 400)

    db = get_db()
    cfg = db.query(AgentConfig).filter_by(agent_id=agent_id).first()
    row = None
    if cfg is not None:
        row = (
            db.query(AgentWahaSession)
            .filter_by(agent_id=cfg.id, session_name=session_name)
            .first()
        )
    if row is None:
        return err("Sesi tidak ditemukan untuk agent ini.", 404)

    try:
        resp = requests.delete(
            f"{WAHA_BASE_URL}/api/sessions/{session_name}",
            headers=_waha_headers(),
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"[WAHA] Gagal menghapus sesi '{session_name}': {e}")
        return err("WAHA server unreachable — sesi tidak dihapus.", 502)
    if resp.status_code >= 400 and resp.status_code != 404:
        print(f"[WAHA] Hapus sesi '{session_name}' ditolak "
              f"({resp.status_code}): {resp.text[:200]}")
        return err(f"WAHA menolak penghapusan sesi (HTTP {resp.status_code}).", 502)

    db.delete(row)
    db.commit()
    return ok(message=f"Perangkat '{session_name}' telah dilogout dan dihapus.")


# =====================================================================
# ENDPOINT: ADMIN MANAGEMENT (khusus superadmin)
# =====================================================================
def _is_last_superadmin(db, admin_id: int) -> bool:
    """True bila admin tsb adalah SATU-SATUNYA superadmin aktif."""
    others = (
        db.query(Admin)
        .filter(Admin.role == AdminRole.SUPERADMIN, Admin.is_active.is_(True), Admin.id != admin_id)
        .count()
    )
    return others == 0


@app.route("/api/admins", methods=["GET"])
@superadmin_required
@api_endpoint
def list_admins():
    """Daftar admin + penugasan agent (pivot admin_agent_access).

    Kolom akses di frontend: superadmin -> "Semua Agent" (implisit, tak
    dicatat di pivot); admin -> daftar agent yang ditugaskan (0..1 agent).
    """
    db = get_db()
    admins, meta = paginate(
        db.query(Admin).order_by(Admin.created_at), default_per_page=10
    )

    access_rows = (
        db.query(AdminAgentAccess.admin_id, AgentConfig.agent_id, AgentConfig.name)
        .join(AgentConfig, AgentConfig.agent_id == AdminAgentAccess.agent_id)
        .all()
    )
    access_by_admin: dict = {}
    for admin_id, agent_id, agent_name in access_rows:
        access_by_admin.setdefault(admin_id, []).append(
            {"agent_id": agent_id, "name": agent_name or agent_id}
        )

    data = []
    for a in admins:
        item = serialize_admin(a)
        item["agent_access"] = access_by_admin.get(a.id, [])
        data.append(item)
    return ok(data=data, meta=meta)


def _validate_agent_id(db, agent_id: str) -> str:
    """Pastikan agent_id ada di agent_configs; raise bila tidak."""
    agent_id = (agent_id or "").strip()
    if not agent_id:
        raise ValueError("Akses agent wajib dipilih untuk role admin.")
    if db.query(AgentConfig).filter_by(agent_id=agent_id).first() is None:
        raise ValueError(f"Agent '{agent_id}' tidak ditemukan.")
    return agent_id


def _replace_agent_access(db, admin_id: int, agent_id: str | None):
    """Ganti seluruh penugasan agent milik satu admin (0 atau 1 baris)."""
    db.query(AdminAgentAccess).filter_by(admin_id=admin_id).delete()
    if agent_id:
        db.add(AdminAgentAccess(admin_id=admin_id, agent_id=agent_id))


@app.route("/api/admins", methods=["POST"])
@superadmin_required
@api_endpoint
def create_admin():
    db = get_db()
    body = request.get_json(silent=True) or {}

    username = (body.get("username") or "").strip().lower()
    password = body.get("password") or ""
    full_name = (body.get("full_name") or "").strip()
    role = (body.get("role") or "admin").strip().lower()

    if not username or not full_name:
        raise ValueError("Username dan nama lengkap wajib diisi.")
    if len(password) < 6:
        raise ValueError("Password minimal 6 karakter.")
    if role not in (AdminRole.ADMIN.value, AdminRole.SUPERADMIN.value):
        raise ValueError("Role harus 'admin' atau 'superadmin'.")
    if db.query(Admin).filter_by(username=username).first():
        raise ValueError(f"Username '{username}' sudah digunakan.")

    # RBAC per-agent: role 'admin' wajib ditugaskan ke SATU agent;
    # superadmin tidak dicatat di pivot (akses implisit semua agent).
    agent_id = None
    if role == AdminRole.ADMIN.value:
        agent_id = _validate_agent_id(db, body.get("agent_id"))

    admin = Admin(
        username=username,
        password_hash=generate_password_hash(password),
        full_name=full_name,
        role=AdminRole(role),
        is_active=bool(body.get("is_active", True)),
    )
    db.add(admin)
    db.flush()  # perlu admin.id untuk baris pivot
    if agent_id:
        db.add(AdminAgentAccess(admin_id=admin.id, agent_id=agent_id))
    db.commit()
    return ok(data=serialize_admin(admin), message="Admin baru berhasil dibuat.", code=201)


@app.route("/api/admins/<int:admin_id>", methods=["PUT"])
@superadmin_required
@api_endpoint
def update_admin(admin_id: int):
    db = get_db()
    admin = db.get(Admin, admin_id)
    if admin is None:
        return err("Admin tidak ditemukan.", 404)

    body = request.get_json(silent=True) or {}

    if "full_name" in body:
        full_name = (body.get("full_name") or "").strip()
        if not full_name:
            raise ValueError("Nama lengkap tidak boleh kosong.")
        admin.full_name = full_name

    if "role" in body:
        role = (body.get("role") or "").strip().lower()
        if role not in (AdminRole.ADMIN.value, AdminRole.SUPERADMIN.value):
            raise ValueError("Role harus 'admin' atau 'superadmin'.")
        # Cegah menurunkan superadmin terakhir menjadi admin biasa
        if admin.role == AdminRole.SUPERADMIN and role != AdminRole.SUPERADMIN.value:
            if _is_last_superadmin(db, admin.id):
                raise ValueError("Tidak bisa menurunkan role: ini satu-satunya superadmin aktif.")
        admin.role = AdminRole(role)

    # RBAC per-agent: penugasan agent ikut disesuaikan saat role/dropdown
    # diubah. superadmin -> pivot dibersihkan; admin -> ganti dengan nilai
    # baru bila dikirim (validasi), bila tidak dikirim penugasan lama bertahan.
    effective_role = admin.role.value if isinstance(admin.role, AdminRole) else str(admin.role)
    if effective_role == AdminRole.SUPERADMIN.value:
        if db.query(AdminAgentAccess).filter_by(admin_id=admin.id).count():
            db.query(AdminAgentAccess).filter_by(admin_id=admin.id).delete()
    elif body.get("agent_id") is not None:
        _replace_agent_access(db, admin.id, _validate_agent_id(db, body.get("agent_id")))

    if "is_active" in body:
        admin.is_active = bool(body["is_active"])
        # Cegah menonaktifkan diri sendiri / superadmin terakhir
        if not admin.is_active:
            if g.current_admin.id == admin.id:
                raise ValueError("Anda tidak dapat menonaktifkan akun sendiri.")
            if admin.role == AdminRole.SUPERADMIN and _is_last_superadmin(db, admin.id):
                raise ValueError("Tidak bisa menonaktifkan: ini satu-satunya superadmin aktif.")

    password = body.get("password") or ""
    if password:
        if len(password) < 6:
            raise ValueError("Password minimal 6 karakter.")
        admin.password_hash = generate_password_hash(password)

    db.commit()
    return ok(data=serialize_admin(admin), message="Data admin berhasil diperbarui.")


@app.route("/api/admins/<int:admin_id>", methods=["DELETE"])
@superadmin_required
@api_endpoint
def delete_admin(admin_id: int):
    db = get_db()
    admin = db.get(Admin, admin_id)
    if admin is None:
        return err("Admin tidak ditemukan.", 404)
    if g.current_admin.id == admin_id:
        return err("Anda tidak dapat menghapus akun sendiri.", 400)
    if admin.role == AdminRole.SUPERADMIN and _is_last_superadmin(db, admin.id):
        return err("Tidak dapat menghapus: ini satu-satunya superadmin aktif.", 400)

    db.delete(admin)
    db.commit()
    return ok(message="Admin berhasil dihapus.")


# =====================================================================
# SEED SUPERADMIN PERTAMA & ENTRYPOINT
# =====================================================================
def seed_superadmin():
    """Buat superadmin pertama bila tabel admins masih kosong.
    Jalankan:  python app.py --seed
    Kredensial bisa diatur via env SEED_ADMIN_USERNAME / SEED_ADMIN_PASSWORD.
    """
    db = SessionLocal()
    try:
        if db.query(Admin).count() > 0:
            print("[OK] Tabel admins sudah berisi data, seed dilewati.")
            return
        username = os.getenv("SEED_ADMIN_USERNAME", "superadmin")
        password = os.getenv("SEED_ADMIN_PASSWORD", "superadmin123")
        admin = Admin(
            username=username,
            password_hash=generate_password_hash(password),
            full_name="Super Admin",
            role=AdminRole.SUPERADMIN,
            is_active=True,
        )
        db.add(admin)
        db.commit()
        print(f"[OK] Superadmin dibuat -> username: {username} | password: {password}")
        print("     ! Segera ganti password ini setelah login pertama.")
    finally:
        db.close()


def reset_admin_password(username: str, new_password: str):
    """Reset password admin dengan hash werkzeug yang valid.
    Jalankan:  python app.py --reset-password <username> <password_baru>

    Berguna bila baris admin lama masih berisi placeholder (bukan hash
    werkzeug) sehingga tidak bisa dipakai login.
    """
    if len(new_password) < 6:
        print("[GAGAL] Password minimal 6 karakter.")
        return
    db = SessionLocal()
    try:
        admin = db.query(Admin).filter_by(username=username).first()
        if admin is None:
            print(f"[GAGAL] Admin '{username}' tidak ditemukan.")
            return
        admin.password_hash = generate_password_hash(new_password)
        db.commit()
        print(f"[OK] Password admin '{username}' berhasil direset.")
    finally:
        db.close()


def set_admin_role(username: str, role: str):
    """Ubah role seorang admin (superadmin/admin).
    Jalankan:  python app.py --set-role <username> <superadmin|admin>

    Berguna untuk mempromosikan admin pertama menjadi superadmin agar tidak
    terkunci dari menu manajemen (RBAC), tanpa menyentuh database manual.
    """
    if role not in (AdminRole.SUPERADMIN.value, AdminRole.ADMIN.value):
        print("[GAGAL] Role harus 'superadmin' atau 'admin'.")
        return
    db = SessionLocal()
    try:
        admin = db.query(Admin).filter_by(username=username).first()
        if admin is None:
            print(f"[GAGAL] Admin '{username}' tidak ditemukan.")
            return
        admin.role = AdminRole(role)
        db.commit()
        print(f"[OK] Role admin '{username}' diubah menjadi '{role}'.")
    finally:
        db.close()


if __name__ == "__main__":
    if "--seed" in sys.argv:
        seed_superadmin()
    elif "--reset-password" in sys.argv:
        idx = sys.argv.index("--reset-password")
        if len(sys.argv) < idx + 3:
            print("Pemakaian: python app.py --reset-password <username> <password_baru>")
        else:
            reset_admin_password(sys.argv[idx + 1], sys.argv[idx + 2])
    elif "--set-role" in sys.argv:
        idx = sys.argv.index("--set-role")
        if len(sys.argv) < idx + 3:
            print("Pemakaian: python app.py --set-role <username> <superadmin|admin>")
        else:
            set_admin_role(sys.argv[idx + 1], sys.argv[idx + 2])
    else:
        # socketio.run (BUKAN app.run) agar Socket.IO aktif saat dev;
        # di production gunicorn tetap memakai app:app (lihat Dockerfile).
        socketio.run(
            app,
            host="127.0.0.1",
            port=int(os.getenv("PORT", "5000")),
            debug=os.getenv("FLASK_DEBUG", "1") == "1",
            allow_unsafe_werkzeug=True,
        )

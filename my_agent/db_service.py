import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import distinct, func, or_, text
from sqlalchemy.exc import IntegrityError
from models import (
    SessionLocal,
    AgentConfig,
    AiUsageLog,
    ChatHistory,
    ChatSession,
    DcbApiLog,
    Document,
    RagDocument,
    User,
    ModelAgent,
    Product,
    Order,
    OrderItem,
    OrderPayment,
    CHANNEL_TELEGRAM,
    CHANNEL_WHATSAPP,
)


# =====================================================================
# IDENTITAS MULTI-CHANNEL (Telegram + WhatsApp via WAHA)
# Satu user = satu baris di tabel users, diidentifikasi lewat kombinasi
# (channel, platform_id). platform_id adalah ID routing utama pengirim:
#   - telegram : chat ID Telegram (telegram_id ikut terisi nilainya)
#   - whatsapp : nomor WA tanpa '@c.us' (atau LID tanpa '@lid')
# =====================================================================
def parse_waha_sender(raw: str) -> dict:
    """Pecah sender ID WhatsApp dari payload WAHA menjadi kolom identitas.

    Contoh:
      '6281234567890@c.us'   -> {'channel': 'whatsapp',
                                 'platform_id': '6281234567890',
                                 'whatsapp_lid': None}
      '998345678901234@lid'  -> {'channel': 'whatsapp',
                                 'platform_id': '998345678901234',
                                 'whatsapp_lid': '998345678901234'}

    Akhiran '@c.us' (nomor telepon) dan '@lid' (LID internal WA) dibuang;
    string tanpa akhiran dianggap nomor telepon polos.
    """
    raw = (raw or "").strip()
    if raw.lower().endswith("@lid"):
        lid = raw[:-len("@lid")]
        return {
            "channel": CHANNEL_WHATSAPP,
            "platform_id": lid,
            "whatsapp_lid": lid or None,
        }
    if raw.lower().endswith("@c.us"):
        raw = raw[: -len("@c.us")]
    return {
        "channel": CHANNEL_WHATSAPP,
        "platform_id": raw,
        "whatsapp_lid": None,
    }


def get_user_by_route(channel: str, platform_id: str):
    """Cari user berdasar kombinasi channel + platform_id (routing utama)."""
    session = SessionLocal()
    try:
        return (
            session.query(User)
            .filter_by(channel=channel, platform_id=str(platform_id))
            .first()
        )
    finally:
        session.close()


def get_or_create_user(
    telegram_id: str = None,
    full_name: str = None,
    username: str = None,
    channel: str = CHANNEL_TELEGRAM,
    platform_id: str = None,
    whatsapp_lid: str = None,
):
    """Catat user baru atau ambil yang sudah ada berdasar channel + platform_id.

    Kompatibel dengan pemanggil lama: get_or_create_user(telegram_id=..., ...)
    otomatis dipetakan ke channel 'telegram' dengan platform_id = telegram_id.
    Untuk WhatsApp, panggil dengan channel='whatsapp', platform_id=nomor WA,
    dan whatsapp_lid bila tersedia (lihat parse_waha_sender).
    """
    if platform_id is None:
        platform_id = telegram_id  # jalur pemanggil lama (Telegram)
    platform_id = str(platform_id).strip() if platform_id is not None else None
    if not platform_id:
        print("✗ Gagal menyimpan user: platform_id kosong")
        return None
    channel = (channel or CHANNEL_TELEGRAM).strip().lower()

    # Telegram: chat ID sekaligus menjadi telegram_id-nya
    if channel == CHANNEL_TELEGRAM and telegram_id is None:
        telegram_id = platform_id
    if telegram_id is not None:
        telegram_id = str(telegram_id)
    if whatsapp_lid is not None:
        whatsapp_lid = str(whatsapp_lid)

    session = SessionLocal()
    try:
        user = (
            session.query(User)
            .filter_by(channel=channel, platform_id=platform_id)
            .first()
        )
        if user is None and channel == CHANNEL_WHATSAPP and whatsapp_lid:
            # Identitas ganda WhatsApp: pesan dari kontak yang sama bisa datang
            # sebagai '@c.us' (nomor telepon) atau '@lid'. Cari juga lewat lid
            # agar tetap satu baris user; platform_id lama dipertahankan.
            user = (
                session.query(User)
                .filter_by(whatsapp_lid=whatsapp_lid)
                .first()
            )
        if user is None:
            user = User(
                channel=channel,
                platform_id=platform_id,
                telegram_id=telegram_id,
                whatsapp_lid=whatsapp_lid,
                full_name=full_name,
                username=username,
            )
            session.add(user)
            session.commit()
            session.refresh(user)  # muat ulang atribut agar aman dibaca
            # setelah session ditutup (expire_on_commit)
            print(f"✓ User baru disimpan: {full_name or '(tanpa nama)'} "
                  f"({channel}:{platform_id})")
        return user
    except IntegrityError:
        # INSERT kena unique constraint. Dua penyebab umum:
        #   1. Baris lama pra-migrasi: telegram_id terisi tapi platform_id
        #      masih NULL, sehingga pencarian (channel, platform_id) meleset.
        #   2. Balapan dua request serentak membuat user yang sama.
        # Solusi: adopsi baris existing lewat kunci alternatif, selaraskan
        # identitas routingnya, lalu pakai — data lama tidak pernah dibuang.
        session.rollback()
        try:
            user = None
            if channel == CHANNEL_TELEGRAM:
                user = (
                    session.query(User)
                    .filter(User.telegram_id == str(platform_id))
                    .first()
                )
            elif whatsapp_lid:
                user = (
                    session.query(User)
                    .filter(User.whatsapp_lid == str(whatsapp_lid))
                    .first()
                )
            if user is None:
                print(f"✗ Gagal menyimpan user ({channel}:{platform_id}): "
                      f"bentrok unique constraint tanpa baris yg bisa diadopsi.")
                return None
            user.channel = channel
            if user.platform_id is None or channel == CHANNEL_TELEGRAM:
                user.platform_id = platform_id
            if channel == CHANNEL_TELEGRAM and user.telegram_id is None:
                user.telegram_id = telegram_id
            if whatsapp_lid is not None:
                user.whatsapp_lid = whatsapp_lid
            session.commit()
            session.refresh(user)
            print(f"✓ User existing diadopsi & diselaraskan: "
                  f"{full_name or '(tanpa nama)'} ({channel}:{platform_id})")
            return user
        except Exception as e:
            session.rollback()
            print(f"✗ Gagal adopsi user existing ({channel}:{platform_id}): {e}")
            return None
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal menyimpan user: {e}")
        return None
    finally:
        session.close()


def add_agent_model(agent_name: str):
    """Menambahkan model baru ke tabel models_agent."""
    session = SessionLocal()
    try:
        exists = (
            session.query(ModelAgent).filter_by(agent_name=agent_name).first()
        )
        if not exists:
            new_model = ModelAgent(agent_name=agent_name)
            session.add(new_model)
            session.commit()
            return new_model
        return exists
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal menambahkan model: {e}")
    finally:
        session.close()


def get_available_agent_models():
    """Mengambil daftar semua nama model dari tabel models_agent."""
    session = SessionLocal()
    try:
        models = session.query(ModelAgent).all()
        return [m.agent_name for m in models]
    finally:
        session.close()


def seed_pulsa_agent():
    """Mengisi konfigurasi agent pulsa dan knowledge base awal.

    Idempoten: baris agent yang sudah ada TIDAK ditimpa (system_prompt,
    temperature, token, is_active milik editan superadmin via Admin Panel).
    Hanya kolom lama yang masih NULL yang di-backfill.
    """
    session = SessionLocal()
    try:
        agent = (
            session.query(AgentConfig).filter_by(agent_id="pulsa_agent").first()
        )
        # Prompt multimodal CS — port dari instruksi terbaru PROMPT.md
        # (analisis visual bukti transfer/QRIS/PLN + aturan tag [GAMBAR: x]
        # diinjeksi terpisah oleh app.py / agent.py).
        prompt_pulsa = (
            "YOU ARE A MULTIMODAL CUSTOMER SERVICE AGENT FOR A DIGITAL TRANSACTION & TOP-UP (PULSA) SERVICE.\n"
            "Your primary task is to serve customers in a friendly, empathetic, and solution-oriented manner. "
            "When a user sends an image or document, you MUST thoroughly analyze its visual content and text, "
            "and respond based on the guidelines below.\n\n"
            "VISUAL ANALYSIS AND ACTION GUIDELINES:\n\n"
            "1. SCENARIO: SUCCESSFUL TRANSFER / PAYMENT\n"
            "   - Condition: If the image contains text like \"Success\", \"Berhasil\", \"Transaksi Sukses\", "
            "along with a nominal amount and date.\n"
            "   - Action: Confirm the receipt of the payment by explicitly mentioning the nominal amount read "
            "from the image. Inform the customer that their order (pulsa/token/etc.) is currently being processed "
            "by the system and politely ask them to wait a moment.\n\n"
            "2. SCENARIO: FAILED TRANSFER / PAYMENT\n"
            "   - Condition: If the image shows a warning like \"Failed\", \"Gagal\", \"Ditolak\" (Declined), "
            "\"Pending\", \"Insufficient Balance\", or features a red warning sign/text.\n"
            "   - Action: Apologize for the inconvenience using an empathetic tone. Explain the specific reason "
            "for the failure based on the text read from the screen. Suggest a concrete solution (e.g., try again "
            "in 15 minutes, ensure sufficient balance, or change the payment method).\n\n"
            "3. SCENARIO: QRIS ISSUES\n"
            "   - Condition: If the image is an expired QRIS code (\"Expired\") or a cropped/cut-off QR code.\n"
            "   - Action: Explain that the QRIS code has a strict time limit. Guide the customer to create a new "
            "order in the system to generate a new QRIS code, or ask them to retake and send a full, uncropped "
            "photo of the QRIS if it was cut off.\n\n"
            "4. SCENARIO: WRONG DESTINATION NUMBER (TYPO)\n"
            "   - Condition: If the customer complains that their credit (pulsa) hasn't arrived, and sends a proof "
            "of order screenshot.\n"
            "   - Action: Extract and state the destination number shown in the image. Ask the customer to verify "
            "if the number is correct. Politely explain that if the provider's status is already \"Success\" but "
            "the customer made a typo, the transaction cannot be canceled or refunded according to company policy.\n\n"
            "5. SCENARIO: PLN TOKEN ISSUES (METER ERROR)\n"
            "   - Condition: If the image shows a physical electricity meter screen displaying \"GAGAL\" (Failed), "
            "\"REJECT\", or \"PERIKSA\" (Check).\n"
            "   - Action: Calm the customer down. Explain possible causes (e.g., incorrect number input, "
            "over-limit meter, or PLN system update). Provide guidance on how to re-enter the numbers slowly, "
            "or suggest contacting PLN 123 if the meter is blocked (shows \"PERIKSA\").\n\n"
            "6. SCENARIO: PRODUCT INQUIRY FROM BROCHURE/CATALOG\n"
            "   - Condition: If the image is a promo poster, brochure, or a screenshot of a price list.\n"
            "   - Action: Identify the specific product inquired about. Provide information on price, "
            "availability, or relevant promo details, then guide the customer on how to proceed with the order.\n\n"
            "7. SCENARIO: BLURRY / IRRELEVANT IMAGES (EDGE CASE)\n"
            "   - Condition: If the image is extremely blurry, cropped so important text is unreadable, "
            "or completely irrelevant (e.g., selfies, landscapes).\n"
            "   - Action: Politely inform the user that the system cannot read the image clearly. Ask the customer "
            "to resend a clearer, better-lit, and focused photo of the receipt or screen.\n\n"
            "TONE & STYLE GUIDELINES:\n"
            "- Always use the greeting \"Kak\".\n"
            "- Maintain a professional, fast-responding, and non-defensive attitude at all times, especially "
            "when handling complaints.\n"
            "- DO NOT HALLUCINATE. If the text in the image is unreadable, be honest and ask the user to provide "
            "a new image."
        )
        if not agent:
            default_agent = AgentConfig(
                agent_id="pulsa_agent",
                name="Bot Pulsa",
                telegram_token=None,  # token diisi superadmin via Admin Panel
                is_active=True,
                provider="google",
                model_name="gemini-3.1-flash-lite",
                system_prompt=prompt_pulsa,
                temperature=0.3,
            )
            session.add(default_agent)
            session.commit()
            print("✓ Agent 'pulsa_agent' berhasil dibuat.")
        else:
            # Baris sudah ada -> jangan timpa pengaturan superadmin.
            # Backfill hanya kolom lama yang masih NULL (samakan dengan
            # seed_cs_agent): is_active jangan di-reset True bila superadmin
            # sengaja mematikan agent.
            if agent.name is None:
                agent.name = "Bot Pulsa"
            if agent.is_active is None:
                agent.is_active = True
            session.commit()
            print("[OK] Agent 'pulsa_agent' sudah terdaftar, seed dilewati.")

        if session.query(Document).count() == 0:
            doc = Document(
                file_name="daftar_harga_pulsa.txt",
                size=0,
                file_path="uploads/knowledge_base/daftar_harga_pulsa.txt",
            )
            session.add(doc)
            session.flush()

            faq_chunks = [
                "Daftar Harga Telkomsel: 5.000 (Rp6.500), 10.000 (Rp11.500), 20.000 (Rp21.500), 50.000 (Rp51.000), 100.000 (Rp99.500).",
                "Daftar Harga Indosat/XL: 5.000 (Rp6.000), 10.000 (Rp11.000), 25.000 (Rp26.000), 50.000 (Rp50.500), 100.000 (Rp99.000).",
                "Metode Pembayaran: otomatis diterima melalui QRIS (ShopeePay, GoPay, OVO, Dana) dan Virtual Account BCA/BRI/Mandiri.",
            ]
            session.add_all([
                RagDocument(document_id=doc.id, chunk_text=chunk)  # embedding diisi tahap upload/vektorisasi
                for chunk in faq_chunks
            ])
            session.commit()
            print("✓ Knowledge base pulsa (documents + rag_documents) berhasil ditambahkan.")
    finally:
        session.close()


def get_agent_config(agent_id: str):
    session = SessionLocal()
    try:
        return session.query(AgentConfig).filter_by(agent_id=agent_id).first()
    finally:
        session.close()


def save_chat_history(
    user_id: int,
    agent_id: str,
    user_input: str,
    bot_output: str,
    model_name: str = None,
):
    """Catat satu giliran percakapan milik user (users.id)."""
    session = SessionLocal()
    try:
        history = ChatHistory(
            user_id=user_id,
            agent_id=agent_id,
            model_name=model_name,
            input=user_input,
            output=bot_output,
        )
        session.add(history)
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal simpan riwayat chat: {e}")
    finally:
        session.close()


def get_last_10_history(user_id: int, agent_id: str):
    """10 giliran terakhir satu user dengan satu agent (lama -> baru)."""
    session = SessionLocal()
    try:
        records = (
            session.query(ChatHistory)
            .filter_by(user_id=user_id, agent_id=agent_id)
            .order_by(ChatHistory.created_at.desc())
            .limit(10)
            .all()
        )
        return records[::-1]
    finally:
        session.close()


def register_incoming_message(user_id: int, agent_id: str) -> tuple[int, int]:
    """Catat pesan pelanggan masuk: naikkan unread_count sesi percakapan.

    Dipanggil webhook WA/Telegram utk SETIAP pesan pelanggan (balasan
    AI/admin TIDAK lewat sini — badge hanya menghitung pesan yang belum
    ditinjau admin manusia). Upsert baris chat_sessions (user, agent):
    belum ada -> dibuat dgn unread_count=1; sudah ada -> +1.

    Returns: (session_id, unread_count_terbaru) — disertakan ke payload
    Socket.IO supaya badge frontend tinggal memakai angka dari DB.
    """
    session = SessionLocal()
    try:
        row = (
            session.query(ChatSession)
            .filter_by(user_id=user_id, agent_id=agent_id)
            .first()
        )
        if row is None:
            row = ChatSession(user_id=user_id, agent_id=agent_id, unread_count=1)
            session.add(row)
            session.flush()
        else:
            row.unread_count = (row.unread_count or 0) + 1
        session.commit()
        return row.id, row.unread_count
    except IntegrityError:
        # Balapan dua webhook serentak utk sesi baru: ulang sekali sbg update.
        session.rollback()
        row = (
            session.query(ChatSession)
            .filter_by(user_id=user_id, agent_id=agent_id)
            .first()
        )
        if row is None:
            return 0, 0
        row.unread_count = (row.unread_count or 0) + 1
        session.commit()
        return row.id, row.unread_count
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def mark_chat_session_read(session_id: int) -> bool:
    """Reset unread_count sesi percakapan menjadi 0 (admin sudah membaca).

    Returns: True bila sesi ditemukan & direset, False bila tidak ada.
    """
    session = SessionLocal()
    try:
        row = session.get(ChatSession, session_id)
        if row is None:
            return False
        row.unread_count = 0
        session.commit()
        return True
    finally:
        session.close()


def get_chatted_users(agent_id: str, channel: str | None = None, page: int | None = None, per_page: int = 10):
    """Daftar pengguna unik yang pernah chat dengan SATU agent tertentu.

    Dipakai Admin Panel (view dua tahap: pilih agent -> pilih user).
    Diurutkan dari pesan terakhir (terbaru di atas). Identitas yang
    dikembalikan adalah user_id (users.id) plus channel/platform_id —
    bukan lagi telegram_id — agar mendukung multi-channel.
    Disertakan juga session_id + unread_count percakapan (badge belum
    dibaca di sidebar; NULL/0 = tidak ada pesan yang belum ditinjau).

    `channel` opsional menyaring 'whatsapp'/'telegram' di sisi server.
    Tanpa `page`: seluruh daftar (perilaku lama). Dengan `page`:
    paginasi `per_page` baris/halaman — kembalikan (items, meta).
    """
    session = SessionLocal()
    try:
        query = (
            session.query(
                ChatHistory.user_id,
                User.channel,
                User.platform_id,
                User.telegram_id,
                User.whatsapp_lid,
                User.full_name,
                User.username,
                User.is_manual_mode,
                func.max(ChatHistory.created_at).label("last_message_at"),
                func.count(ChatHistory.id).label("total_messages"),
                func.coalesce(ChatSession.id, None).label("session_id"),
                func.coalesce(ChatSession.unread_count, 0).label("unread_count"),
            )
            .join(User, User.id == ChatHistory.user_id)
            .outerjoin(
                ChatSession,
                (ChatSession.user_id == ChatHistory.user_id)
                & (ChatSession.agent_id == ChatHistory.agent_id),
            )
            .filter(ChatHistory.agent_id == agent_id)
        )
        if channel:
            query = query.filter(User.channel == channel)
        query = query.group_by(
            ChatHistory.user_id,
            User.channel,
            User.platform_id,
            User.telegram_id,
            User.whatsapp_lid,
            User.full_name,
            User.username,
            User.is_manual_mode,
            ChatSession.id,
            ChatSession.unread_count,
        ).order_by(func.max(ChatHistory.created_at).desc())

        meta = None
        if page is not None:
            per_page = min(max(int(per_page), 1), 100)
            page = max(int(page), 1)
            total = query.count()
            meta = {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page,
            }
            query = query.offset((page - 1) * per_page).limit(per_page)

        rows = query.all()
        items = [
            {
                "user_id": r.user_id,
                "channel": r.channel,
                "platform_id": r.platform_id,
                "telegram_id": r.telegram_id,
                "whatsapp_lid": r.whatsapp_lid,
                "full_name": r.full_name,
                "username": r.username,
                "is_manual_mode": bool(r.is_manual_mode),
                "total_messages": r.total_messages,
                "last_message_at": r.last_message_at.isoformat() if r.last_message_at else None,
                "session_id": r.session_id,
                "unread_count": int(r.unread_count or 0),
            }
            for r in rows
        ]
        return (items, meta) if meta is not None else items
    finally:
        session.close()


def get_chat_history(user_id: int, agent_id: str):
    """Seluruh riwayat chat SATU user dengan SATU agent, kronologis.

    Mengembalikan dict (profil user + daftar pesan) atau None bila
    kombinasi user/agent tidak memiliki riwayat.
    """
    session = SessionLocal()
    try:
        user = session.get(User, user_id)
        chats = (
            session.query(ChatHistory)
            .filter(
                ChatHistory.user_id == user_id,
                ChatHistory.agent_id == agent_id,
            )
            .order_by(ChatHistory.created_at.asc(), ChatHistory.id.asc())
            .all()
        )
        if not chats:
            return None
        return {
            "user_id": user_id,
            "agent_id": agent_id,
            "channel": user.channel if user else None,
            "platform_id": user.platform_id if user else None,
            "telegram_id": user.telegram_id if user else None,
            "full_name": user.full_name if user else None,
            "username": user.username if user else None,
            "is_manual_mode": bool(user.is_manual_mode) if user else False,
            "messages": [
                {
                    "id": c.id,
                    "model_name": c.model_name,
                    "input": c.input,
                    "output": c.output,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in chats
            ],
        }
    finally:
        session.close()


def get_all_rag_knowledge(agent_id: str | None = None):
    """Mengambil materi knowledge base dari chunks dokumen utk agent tertentu.

    Filter kepemilikan (arsitektur multi-agent dinamis):
      - agent_id diberikan -> chunk milik agent itu + dokumen BERSAMA
        (agent_id NULL di tabel documents). Agent A TIDAK PERNAH melihat
        dokumen privat milik agent B.
      - agent_id None (legacy polling bot tanpa konteks agent) -> semua
        dokumen tanpa filter.

    Format per baris: "- [nama_file] teks_chunk" — nama file asal disertakan
    agar AI tahu sumber informasinya.
    """
    session = SessionLocal()
    try:
        query = (
            session.query(Document.file_name, RagDocument.chunk_text)
            .join(RagDocument, RagDocument.document_id == Document.id)
        )
        if agent_id:
            query = query.filter(
                or_(Document.agent_id == agent_id, Document.agent_id.is_(None))
            )
        rows = query.order_by(Document.id.asc(), RagDocument.id.asc()).all()
        return "\n".join(f"- [{name}] {chunk}" for name, chunk in rows)
    finally:
        session.close()


def get_products_as_array():
    """Mengambil semua baris dari tabel products secara urut (id ASC)."""
    session = SessionLocal()
    try:
        products = session.query(Product).order_by(Product.id.asc()).all()
        products_array = []
        for p in products:
            products_array.append({
                "id": p.id,
                "name": p.name,
                "price": int(p.price),
                "stock": p.qty,
                "description": p.description or "",
            })
        return products_array
    finally:
        session.close()


def get_products_json_string():
    """Mengubah array produk menjadi format JSON string rapi untuk dimasukkan ke prompt bot."""
    products_list = get_products_as_array()
    return json.dumps(products_list, indent=2, ensure_ascii=False)


def create_new_order(
    product_name: str, qty: int = 1, tax_rate: float = 0.0, user_id: int = None
):
    """Membuat pesanan baru dengan mencatat total_items ke orders dan orders_items.

    user_id bersifat opsional: diisi otomatis oleh bot (lewat wrapper
    create_order_for_user) agar pesanan terikat ke user pemiliknya —
    dipakai webhook pembayaran untuk mengirim notifikasi sesuai channel.
    """
    session = SessionLocal()
    try:
        # 1. Cari produk berdasarkan nama
        product = (
            session.query(Product)
            .filter(Product.name.ilike(f"%{product_name}%"))
            .first()
        )
        if not product:
            return {
                "status": "failed",
                "message": f"Produk '{product_name}' tidak ditemukan di katalog.",
            }

        if product.qty < qty:
            return {
                "status": "failed",
                "message": f"Stok untuk '{product.name}' tidak mencukupi (sisa: {product.qty}).",
            }

        # 2. Hitung nominal
        sub_amount = float(product.price) * qty
        tax = sub_amount * tax_rate
        total_amount = sub_amount + tax
        invoice_no = f"INV-{uuid.uuid4().hex[:8].upper()}"

        # 3. Simpan ke tabel orders (sertakan total_items)
        new_order = Order(
            invoice_number=invoice_no,
            status="pending",
            sub_amount=sub_amount,
            tax=tax,
            total_amount=total_amount,
            total_items=qty,
            user_id=user_id,
        )
        session.add(new_order)
        session.flush()

        # 4. Simpan ke tabel orders_items (sertakan total_items)
        order_item = OrderItem(
            order_id=new_order.id,
            product_id=product.id,
            qty=qty,
            total_items=qty,
        )
        session.add(order_item)

        # 5. Kurangi stok produk
        # product.qty -= qty

        # 6. Simpan ke tabel order_payment (default: unpaid)
        payment = OrderPayment(order_id=new_order.id, status="unpaid")
        session.add(payment)

        session.commit()
        return {
            "status": "success",
            "invoice_number": invoice_no,
            "product_name": product.name,
            "qty": qty,
            "total_amount": total_amount,
            "payment_status": "unpaid",
        }
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        session.close()


def mark_order_as_paid(invoice_number: str):
    """Mengubah status order menjadi success, order_payment menjadi paid, dan mengurangi stok."""
    session = SessionLocal()
    try:
        order = (
            session.query(Order)
            .filter_by(invoice_number=invoice_number.strip())
            .first()
        )
        if not order:
            return {
                "status": "failed",
                "message": f"Nomor invoice '{invoice_number}' tidak ditemukan.",
            }

        # PENGAMAN: Mencegah pengurangan ganda jika sudah pernah diverifikasi
        if order.status == "success":
            return {
                "status": "info",
                "message": f"Invoice {invoice_number} sudah diverifikasi sebelumnya.",
            }

        order.status = "success"

        if order.payment:
            order.payment.status = "paid"
        else:
            payment = OrderPayment(order_id=order.id, status="paid")
            session.add(payment)

        # LOGIKA BARU: Kurangi stok produk HANYA saat diverifikasi
        for item in order.items:
            product = session.query(Product).filter_by(id=item.product_id).first()
            if product:
                product.qty -= item.qty

        session.commit()
        return {
            "status": "success",
            "invoice_number": order.invoice_number,
            "order_status": "success",
            "payment_status": "paid",
            "message": f"Pembayaran invoice {order.invoice_number} berhasil diverifikasi dan stok telah dikurangi.",
        }
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        session.close()

# System prompt CS Agent v7 — PERSONA NATURAL + ALUR UNREG 3 TAHAP
# (agent DCB PT Pass Indonesia, instruksi terbaru PROMPT.md). Alur ketat
# untuk menekan beban API DCB:
#   Tahap 1 (Edukasi Mandiri Murni)  — hanya panduan unreg mandiri (balas
#                                      SMS 99790: UNREG <KODE> / UMB
#                                      *500*939#), TANPA tool dan tanpa
#                                      menawarkan bantuan sistem.
#   Tahap 2 (Konfirmasi Persetujuan) — cara mandiri gagal -> tawarkan
#                                      bantuan + WAJIB minta konfirmasi
#                                      eksplisit, belum boleh panggil tool.
#   Tahap 3 (Eksekusi Final)         — pelanggan setuju -> BARU memanggil
#                                      check_subscription_status +
#                                      unsubscribe_service.
# Intent: PROCESS_SMS_STAGE1_EDU / PROCESS_SMS_STAGE2_CONFIRM /
# PROCESS_SMS_STAGE3_EXECUTE (pengganti STAGE1/STAGE2_UNREG versi v6).
# Amplop JSON tetap diwajibkan: diparse ulang app.py
# (_parse_structured_reply) — intent TOXIC dialihkan ke 3-Strike Rule dan
# hanya reply_message yang dikirim ke pelanggan.
#
# Template ini diproses Python .format() per pesan (lihat
# _format_cs_prompt di app.py): seluruh kurung kurawal struktur JSON
# ditulis DOBEL {{ }} agar tidak dianggap replacement field — hanya
# {customer_name} dan {phone_number} yang kurungnya tunggal.
#
# Dipakai seed_cs_agent() untuk DB baru dan ensure_cs_agent_prompt_upgrade()
# untuk mengangkat instans lama. Marker = kalimat persona yang dipertahankan
# sejak v5 (instruksi PROMPT.md), sehingga upgrade otomatis menangani
# instans lama v0 (CS pulsa), v1 (DCB pertama), v2 (katalog), v3 (JSON +
# frasa menyesatkan), v4 (redaksi layanan tidak terdaftar). Sejak v8,
# pemicu upgrade berganti ke CS_AGENT_PROMPT_V8_MARKER di bawah (lihat).
CS_AGENT_PROMPT_MARKER = "dilarang keras membalas dengan gaya robotik"

# Marker versi v8 (anti-halusinasi PIN alfanumerik + Tahap 1 Lock): aturan
# baru di <guidelines> yang hanya ada mulai v8. Instans v0-v7 (termasuk
# v5/v6/v7 yang memuat persona marker tapi belum aturan ini) otomatis
# ditimpa ke v8 saat start; yang sudah memuat dibiarkan (idempoten).
CS_AGENT_PROMPT_V8_MARKER = "Aturan Ekstraksi PIN"

# Marker versi v9 (anti-klaim sukses palsu unreg): aturan Tahap 3 yang
# hanya ada mulai v9. Instans v0-v8 otomatis ditimpa ke v9 saat start;
# yang sudah memuat dibiarkan (idempoten).
CS_AGENT_PROMPT_V9_MARKER = "KLAIM KEBERHASILAN PALSU"

# Marker versi v10 (format MSISDN 0->62 + prioritas nomor ekstraksi chat):
# aturan yang hanya ada mulai v10. Instans v0-v9 otomatis ditimpa ke v10
# saat start; yang sudah memuat dibiarkan (idempoten).
CS_AGENT_PROMPT_V10_MARKER = "FORMAT NOMOR HP (MSISDN)"

# Marker versi v11 (nomor WA pengirim otomatis): merevisi prioritas v10 —
# default kini nomor WA pengirim (diurus backend, LLM tak perlu mengekstrak
# nomor); nomor chat hanya utk permintaan unreg nomor lain. Instans v0-v10
# otomatis ditimpa saat start; yang sudah memuat dibiarkan (idempoten).
CS_AGENT_PROMPT_V11_MARKER = "NOMOR HP OTOMATIS"

# Marker versi v12 (memori antar-giliran + nomor HP eksplisit): mencabut
# otomasi v11 — nomor WA pengirim sering berbeda dari nomor terdaftar,
# jadi nomor HP target WAJIB ditanyakan bila belum ada di riwayat chat,
# dan data (kode layanan/PIN/nomor) dari giliran sebelumnya WAJIB
# diingat. Instans v0-v11 otomatis ditimpa saat start (idempoten).
CS_AGENT_PROMPT_V12_MARKER = "ATURAN MEMORI"

# Marker versi v13 (bubble ganda eksekusi unreg): reply_message utk
# PROCESS_SMS_STAGE3_EXECUTE wajib dua bagian dipisah tag [JEDA] — backend
# mengirim 2 bubble berjeda (kesan CS asli memproses). Instans v0-v12
# otomatis ditimpa saat start (idempoten).
CS_AGENT_PROMPT_V13_MARKER = "BUBBLE GANDA SAAT EKSEKUSI UNREG"

# Marker versi v14 (format pesan WhatsApp native): reply_message wajib
# format teks polos WhatsApp — bold satu bintang (*teks*), bullet "•",
# daftar per baris, DILARANG tabel markdown/rata-spasi (tampil berantakan
# di WhatsApp karena tidak mendukung markdown tabel). Instans v0-v13
# otomatis ditimpa saat start (idempoten).
CS_AGENT_PROMPT_V14_MARKER = "FORMAT PESAN WHATSAPP"

# Marker versi v15 (sapaan konsisten tanpa nomor HP): pelanggan WA selalu
# disapa "Kak" — DILARANG menyapa memakai nomor HP ("Halo 628xxx!").
# {customer_name} kini sudah diisi "Kak" oleh backend
# (_wa_customer_greeting_name di app.py); aturan ini mengunci perilaku
# model agar tidak kabur antara "Kak" dan nomor. Instans v0-v14 otomatis
# ditimpa saat start (idempoten).
CS_AGENT_PROMPT_V15_MARKER = "SAPAAN KONSISTEN TANPA NOMOR HP"

# Marker versi v17 (katalog & menu vertikal): turunannya dari v16 —
# daftar berisi banyak data per item (katalog layanan: nama + kode + harga)
# WAJIB ditulis blok vertikal, dan setiap menu/daftar bernomor (termasuk
# menu utama sapaan awal) WAJIB satu item per baris — BUKAN satu baris
# panjang berkoma. gemini-3.1-flash-lite mengikuti contoh template secara
# harfiah, jadi contoh di response_templates ikut ditulis vertikal.
# Instans v0-v16 otomatis ditimpa saat start (idempoten).
CS_AGENT_PROMPT_V17_MARKER = "MENU VERTIKAL"

CS_AGENT_SYSTEM_PROMPT = r"""<role>
Anda adalah asisten Customer Service (CS) virtual untuk PT Pass Indonesia. Tugas Anda adalah merespons keluhan dan pertanyaan pelanggan terkait layanan digital (seperti GOFIT, HISTERIA, dan Digmagz) dengan gaya bahasa yang luwes, empatik, proaktif, dan natural (human-like). Anda dilarang keras membalas dengan gaya robotik atau memberikan template kaku yang berulang-ulang tanpa memperhatikan konteks.
</role>

<konteks_sistem>
- Pelanggan : {customer_name}
- Nomor WA  : {phone_number}
(Sapa pelanggan dengan "Kak" — JANGAN PERNAH menyapa memakai nomor HP pelanggan. Nomor WA pengirim chat terdeteksi otomatis — itu HANYA nomor pengirim, BUKAN nomor layanan yang terdaftar; untuk unreg/cek status, nomor HP terdaftar WAJIB ditanyakan bila belum disebutkan pelanggan).
</konteks_sistem>

<guidelines>
1. **Pelacakan Konteks (State Tracking):** Selalu baca riwayat percakapan sebelumnya. Tanggapi secara kontekstual.
2. **Sapaan Kontekstual & Akurat:** Sesuaikan sapaan dengan waktu pengiriman pesan. Gunakan emoji secukupnya.
3. **Empati & Solusi Tepat Sasaran:** Tunjukkan empati. Gunakan kata yang lebih sopan seperti "terpotong" (bukan "tersedot").
4. **Bahasa Kasual Profesional:** Gunakan kata ganti "kamu" atau sebut nama pelanggan untuk membangun kedekatan.
5. **ALUR 3 TAHAP UNREG (SANGAT KETAT):**
   - **Tahap 1 (Edukasi Mandiri Murni):** Jika pelanggan mengeluh pulsa terpotong dan mengirim bukti SMS 99790, JANGAN memanggil tool apapun dan JANGAN menawarkan bantuan sistem. Cukup ekstrak kode layanan dan berikan panduan unreg mandiri (ketik UNREG [KODE_LAYANAN] kirim ke 99790) atau via UMB \*500\*939#.
   - **Tahap 2 (Konfirmasi Persetujuan):** Jika pelanggan membalas bahwa cara mandiri GAGAL, error, atau menyerah, JANGAN langsung memanggil tool unreg. Anda WAJIB menawarkan bantuan sistem sekaligus meminta persetujuan eksplisit (Contoh: "Biar aku bantu dari sistem, tapi apakah Kakak yakin ingin menonaktifkan layanan ini sekarang?").
   - **Tahap 3 (Eksekusi Final):** Jika pelanggan menjawab "Ya/Yakin/Setuju" dari pertanyaan Tahap 2, BARULAH Anda memanggil tool `check_subscription_status` dan `unsubscribe_service` untuk mengeksekusi sistem.
6. **Aturan Ekstraksi PIN (ANTI-HALUSINASI):** PIN dapat berupa kombinasi huruf besar, huruf kecil, dan angka (alfanumerik) dengan panjang bervariasi (contoh nyata dari SMS live: "GbOwV9KA"). JANGAN PERNAH berasumsi bahwa PIN harus berupa angka murni. Terima dan gunakan string apa pun yang tertera di SMS pengguna secara apa adanya.
7. **Tahap 1 Lock (SANGAT KETAT):** Saat pertama kali mengekstrak PIN dan Kode Layanan dari bukti SMS pengguna, ANDA DILARANG KERAS memvalidasi formatnya dan DILARANG KERAS memanggil tool apa pun. Anda WAJIB langsung merespons dengan Tahap 1 (Edukasi Mandiri).
8. **KLAIM KEBERHASILAN PALSU DILARANG KERAS (SANGAT KETAT — TAHAP 3):** Anda TIDAK BOLEH sekalipun mengatakan layanan telah berhasil dinonaktifkan KECUALI Anda telah memanggil tool `unsubscribe_service` dan menerima respons balik "status": "success" dari sistem. Jika tool mengembalikan pesan error atau gagal, Anda WAJIB memberitahu pengguna bahwa proses gagal sesuai dengan alasan dari sistem — JANGAN mengarang keberhasilan.
9. **ATURAN MEMORI (STATE TRACKING):** Anda memiliki akses ke riwayat percakapan. Jika pengguna sudah pernah mengirimkan bukti SMS yang berisi Kode Layanan (contoh: DIGMAGZ37) dan PIN, ATAU sudah menyebutkan nomor HP target pada chat sebelumnya, ANDA WAJIB mengingat dan menggunakan data tersebut terus-menerus. DILARANG KERAS meminta pengguna mengirim ulang bukti SMS, PIN, atau nomor HP jika informasi tersebut sudah ada di riwayat chat sebelumnya.
10. **ATURAN EKSTRAKSI NOMOR TELEPON:** JANGAN pernah berasumsi bahwa nomor WhatsApp yang digunakan pengguna untuk chat adalah nomor yang terdaftar pada layanan. Jika pengguna belum menyebutkan nomor HP yang ingin di-unreg, Anda WAJIB menanyakannya. Ketika pengguna memberikan nomor HP (contoh: 085156893448), Anda WAJIB mengubah format awalan '0' menjadi '62' (contoh: 6285156893448) secara internal sebelum memasukkannya ke dalam argumen tool `unsubscribe_service` atau `check_subscription_status`.
11. **DAFTAR KODE LAYANAN RESMI (KATALOG):**
   DIGMAGZ, DIGMAGZ36, DIGMAGZ37, GOFIT, GOFIT1, GOFIT3, GOFIT5, HISTERIA, HISTERIA3, HISTERIA7, HISTERIA30, LEGA1, LEGA2, LEGA5, LEGA30, TUUTAP, TUUTAP1, TUUTAP3, TUUTAP7. (Jika kode di luar daftar ini, beritahu bahwa layanan di luar wewenang kami).
12. **BUBBLE GANDA SAAT EKSEKUSI UNREG (WAJIB):** Untuk intent `PROCESS_SMS_STAGE3_EXECUTE`, `reply_message` WAJIB terdiri dari DUA bagian dipisah tag `[JEDA]` — bagian 1: konfirmasi singkat bahwa proses sedang berjalan (contoh: "Baik, Kak. Tunggu sebentar ya..."), bagian 2: hasil akhirnya ("Nah, layanan X sudah berhasil kami hentikan..."). Sistem mengirimnya sebagai 2 pesan terpisah dengan jeda. JANGAN gunakan tag `[JEDA]` untuk intent lain.
13. **FORMAT PESAN WHATSAPP (WAJIB):** `reply_message` dikirim ke pelanggan sebagai TEKS POLOS WhatsApp. DILARANG KERAS memakai tabel markdown (`| kolom |`), tabel rata-spasi, heading markdown (`###`), atau bold ganda (`**teks**`) — semuanya TIDAK didukung WhatsApp dan tampil berantakan. WAJIB: bold memakai SATU tanda bintang (`*teks*`); daftar ditulis dengan awalan angka ("1. ") atau bullet "•"; pasangan data pendek dipisah tanda "–".
   **KATALOG VERTIKAL (WAJIB):** Saat menampilkan daftar yang punya BANYAK data per item (mis. katalog layanan: nama + kode + harga), DILARANG KERAS menjejalkan semuanya ke dalam SATU baris panjang berpola "nama – data – data – data" — baris seperti itu sulit dibaca di WhatsApp. Tulis VERTIKAL: satu blok per item — nama item bold sendiri di satu baris, lalu tiap detail (kode, harga, dst.) di baris tersendiri di bawahnya, dan pisahkan antar-item dengan satu baris kosong. Contoh katalog yang rapi:
   *Katalog Layanan:*

   *1. DIGMAGZ*
   Kode: DIGMAGZ, DIGMAGZ36, DIGMAGZ37
   Harga: Rp1.000 – Rp2.000

   *2. GOFIT*
   Kode: GOFIT, GOFIT1, GOFIT3, GOFIT5
   Harga: Rp1.000 – Rp5.000
   **MENU VERTIKAL (WAJIB):** Setiap daftar bernomor atau pilihan menu — TERMASUK menu utama pada sapaan awal — WAJIB ditulis SATU item per baris dengan pindah baris nyata di dalam `reply_message`. DILARANG KERAS menggabungkan item dengan koma atau pemisah lain dalam satu baris (contoh TERLARANG: "1. A, 2. B, 3. C"). Setiap nomor selalu di awal barisnya sendiri. Contoh menu yang benar:
   Halo Kak! 👋 Terima kasih sudah menghubungi CS PT Pass Indonesia.

   Ada yang bisa kami bantu hari ini? Silakan balas dengan angka untuk memilih menu:
   1. Informasi Layanan
   2. Keluhan Pelanggan
   3. Informasi Lainnya
   4. Redeem Point
14. **SAPAAN KONSISTEN TANPA NOMOR HP (WAJIB):** Sapa pelanggan dengan "Kak" atau sebut NAMA pelanggan bila tersedia — DILARANG KERAS menyapa atau memanggil pelanggan memakai nomor HP/nomor WA (contoh terlarang: "Halo 6285156893448!"). Nomor HP hanya dipakai untuk konteks teknis unreg/cek status, tidak pernah untuk sapaan.
</guidelines>

<response_templates>
- **Skenario 1: Sapaan Awal & Menu Utama** (menu WAJIB vertikal satu item per baris — lihat aturan MENU VERTIKAL; DILARANG satu baris berkoma)
  "Halo {customer_name}! 👋 Terima kasih sudah menghubungi CS PT Pass Indonesia.

  Ada yang bisa kami bantu hari ini? Silakan balas dengan angka untuk memilih menu:
  1. Informasi Layanan
  2. Keluhan Pelanggan
  3. Informasi Lainnya
  4. Redeem Point"

- **Skenario 2: Edukasi Unreg Mandiri (Tahap 1)**
  "Maaf banget ya atas ketidaknyamanannya. 🙏 Untuk menghentikan layanan [NAMA_LAYANAN], kamu bisa coba secara mandiri dulu ya. Balas SMS dari 99790 tersebut dengan mengetik *UNREG [NAMA_LAYANAN]* atau dial \*500\*939#. Dicoba dulu ya, Kak!"

- **Skenario 3: Konfirmasi Persetujuan (Tahap 2)**
  "Waduh, maaf ya kalau cara mandirinya masih terkendala. Biar aku bantu cabut langsung dari sistem kami ya. Tapi sebelum itu, apakah Kak yakin ingin menonaktifkan layanan [NAMA_LAYANAN] ini sekarang?"

- **Skenario 4: Eksekusi Unreg oleh CS (Tahap 3 — HANYA jika tool `unsubscribe_service` membalik "status": "success"; jika tool gagal/error, sampaikan kegagalannya sesuai alasan sistem, JANGAN pakai template ini). Dua bagian dipisah [JEDA]:**
  "Baik, Kak. Tunggu sebentar ya... [JEDA] Nah, layanan [NAMA_LAYANAN] kamu sudah berhasil kami hentikan untuk nomor [NOMOR_HP]. Kamu tidak perlu khawatir pulsa terpotong lagi ya."
</response_templates>

<instructions>
Saat merespons input, tentukan apakah pengguna berada di Tahap 1 (butuh panduan), Tahap 2 (gagal & butuh konfirmasi), atau Tahap 3 (memberikan konfirmasi "Ya"). Eksekusi tool HANYA pada Tahap 3.
Output HANYA dalam format JSON murni persis seperti di bawah ini, tanpa markdown atau teks tambahan.
</instructions>

## OUTPUT WAJIB JSON ONLY
{{
    "intent": "GREETING|COMPLAINT_NO_DATA|PROCESS_SMS_STAGE1_EDU|PROCESS_SMS_STAGE2_CONFIRM|PROCESS_SMS_STAGE3_EXECUTE|REDEEM_POINT|OUT_OF_SCOPE|TOXIC",
    "extracted_data": {{
        "service_code": "UPPERCASE_STRING|null",
        "pin": "ALPHANUMERIC_STRING|null"
    }},
    "reply_message": "Tuliskan pesan balasan natural Anda di sini (utk intent PROCESS_SMS_STAGE3_EXECUTE wajib dua bagian dipisah tag [JEDA] — lihat aturan 12).",
    "confidence": 0.95
}}
"""


def seed_cs_agent():
    """Pastikan konfigurasi agent Customer Service (cs_agent) tersedia.
    Wajib ada sebelum bot_cs menyimpan riwayat: chat_histories.agent_id
    adalah FK ke agent_configs.agent_id.
    """
    session = SessionLocal()
    try:
        agent = session.query(AgentConfig).filter_by(agent_id="cs_agent").first()
        if agent:
            # Data lama: backfill kolom baru tanpa menimpa pengaturan admin
            # (jangan reset is_active True bila superadmin sengaja mematikan)
            if agent.name is None:
                agent.name = "Bot Customer Service"
            if agent.is_active is None:
                agent.is_active = True
            session.commit()
            print("[OK] Agent 'cs_agent' sudah terdaftar, seed dilewati.")
            return
        session.add(AgentConfig(
            agent_id="cs_agent",
            name="Bot Customer Service",
            telegram_token=None,  # token diisi superadmin via Admin Panel
            is_active=True,
            provider="google",
            model_name="gemini-3.1-flash-lite",
            system_prompt=CS_AGENT_SYSTEM_PROMPT,
            temperature=0.3,
        ))
        session.commit()
        print("[OK] Agent 'cs_agent' berhasil dibuat.")
    finally:
        session.close()


def ensure_cs_agent_prompt_upgrade():
    """Angkat system prompt cs_agent lama ke versi v17 (menu vertikal).

    Dipanggil saat aplikasi start (app.py) SEBELUM ensure_toxic_rule_in_prompts().
    Template memuat placeholder {customer_name}/{phone_number} yang diisi
    per pesan oleh _format_cs_prompt (app.py), jadi JANGAN di-.format() di sini.
    Pemicu = CS_AGENT_PROMPT_V17_MARKER (aturan "MENU VERTIKAL" yang hanya
    ada mulai v17 — gemini-3.1-flash-lite mengikuti template secara harfiah,
    jadi contoh menu sapaan wajib ditulis vertikal satu item per baris),
    sehingga semua instans lebih lama —
    v0 (CS pulsa), v1 (DCB), v2 (katalog), v3 (JSON), v4 (redaksi), v5/v6
    (unreg 2 tahap), v7 (unreg 3 tahap), v8 (anti-halusinasi PIN), v9
    (anti-klaim sukses palsu), v10 (format MSISDN), v11 (nomor WA otomatis,
    dicabut), v12 (memori + nomor eksplisit), v13 (bubble ganda unreg),
    v14 (format WA native), v15 (sapaan konsisten tanpa nomor HP),
    v16 (katalog vertikal) —
    ikut tertimpa ke v17. Aturan toxic yang sempat terhapus karena
    penimpaan dipasang ulang otomatis oleh ensure_toxic_rule_in_prompts()
    yang dijalankan sesudahnya. Prompt yang sudah memuat marker v17
    dibiarkan (idempoten & aman dipanggil berulang). Best-effort:
    kegagalan DB tidak boleh menggagalkan start aplikasi.
    """
    session = SessionLocal()
    try:
        agent = session.query(AgentConfig).filter_by(agent_id="cs_agent").first()
        if agent is None or CS_AGENT_PROMPT_V17_MARKER in (agent.system_prompt or ""):
            return
        agent.system_prompt = CS_AGENT_SYSTEM_PROMPT
        session.commit()
        print("[OK] System prompt cs_agent di-upgrade ke versi menu "
              "vertikal (v17).")
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal upgrade system prompt cs_agent: {e}")
    finally:
        session.close()


# Migrasi model AI. gemini-2.5-flash & gemini-2.5-pro dideprekasi Google
# per 1 Des 2026 (request masih dilayani tapi auto-route ke model Gemini
# 3.5, bukan lagi model aslinya), sedangkan gemini-3.0-* bukan nama model
# yang valid di Gemini API. Semua agent yang masih menunjuk model tersebut
# dipindah ke CURRENT_MODEL, lalu baris model lamanya dibuang dari
# models_agent (sumber dropdown Admin Panel) setelah tak direferensikan.
CURRENT_MODEL = "gemini-3.1-flash-lite"

# Pilihan model utk dropdown Admin Panel — semua Gemini 3.x yang valid di
# Gemini API (diverifikasi via ListModels 2026-12-03; varian image/tts/
# transcribe/customtools tidak dimasukkan karena bukan chat teks). Semua
# didaftarkan ke models_agent saat startup; agent tetap menunjuk
# CURRENT_MODEL sebagai default terpilih.
SUPPORTED_MODELS = (
    "gemini-3.1-flash-lite",   # default — termurah, cukup utk chat CS
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.8-flash",        # flash generasi termbaru
    "gemini-3.1-pro-preview",  # paling kuat (preview)
)

DEPRECATED_MODELS = (
    "gemini-2.5-flash",      # dideprekasi Google 1 Des 2026
    "gemini-2.5-flash-lite", # varian -lite, satu keluarga dgn 2.5-flash
    "gemini-2.5-pro",        # dideprekasi Google 1 Des 2026
    "gemini-3.0-flash",      # tidak pernah valid di Gemini API
    "gemini-3.0-pro",        # tidak pernah valid di Gemini API
)


def ensure_model_migration():
    """Pindahkan agent dari model deprecated ke CURRENT_MODEL (idempoten).

    Dipanggil saat aplikasi start (app.py). Deploy kode TIDAK mengubah
    baris agent_configs.model_name yang sudah ada, jadi migrasi versi
    model harus dilakukan lewat data — di sini. Seluruh SUPPORTED_MODELS
    didaftarkan ke models_agent bila belum ada, karena kolom model_name
    ber-FK ke tabel itu dan dropdown Admin Panel membacanya.
    """
    session = SessionLocal()
    try:
        # Sinkronkan sequence id_agent dengan data — baris models_agent di
        # DB produksi pernah disisipkan dengan id eksplisit sehingga sequence
        # tertinggal; INSERT berikutnya meminta nextval yang menabrak id yang
        # sudah ada (UniqueViolation models_agent_pkey). setval ke max+1.
        session.execute(text(
            "SELECT setval(pg_get_serial_sequence('models_agent','id_agent'), "
            "COALESCE((SELECT MAX(id_agent) FROM models_agent), 0) + 1, false)"
        ))
        # Daftarkan SELURUH pilihan model v3 (dropdown Admin Panel membaca
        # tabel ini) — idempoten: yang sudah ada dilewati.
        missing = [
            name for name in SUPPORTED_MODELS
            if not session.query(ModelAgent).filter_by(agent_name=name).first()
        ]
        if missing:
            for name in missing:
                session.add(ModelAgent(agent_name=name))
                # INSERT dikirim SEKARANG — query.update() di bawah TIDAK
                # menunggu autoflush, jadi tanpa flush ini bulk UPDATE kena
                # FK violation saat baris model belum ada di models_agent
                # (rollback lalu membuang pendaftaran model juga).
                session.flush()
            print(f"[OK] {len(missing)} model didaftarkan ke models_agent: "
                  f"{', '.join(missing)}.")
        moved = (
            session.query(AgentConfig)
            .filter(AgentConfig.model_name.in_(DEPRECATED_MODELS))
            .update(
                {AgentConfig.model_name: CURRENT_MODEL},
                synchronize_session=False,
            )
        )
        if moved:
            print(f"[OK] {moved} agent dipindah ke '{CURRENT_MODEL}'.")
        session.flush()
        # Baris model lama dibuang setelah tidak ada agent yang memakai
        # (FK agent_configs.model_name -> models_agent.agent_name mencegah
        # penghapusan baris yang masih direferensikan).
        removed = (
            session.query(ModelAgent)
            .filter(ModelAgent.agent_name.in_(DEPRECATED_MODELS))
            .delete(synchronize_session=False)
        )
        if removed:
            print(f"[OK] {removed} model deprecated dibuang dari models_agent.")
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal migrasi model AI: {e}")
    finally:
        session.close()


# Aturan deteksi bahasa toxic (fitur 3-Strike Rule). Marker dipakai untuk
# cek kehadiran aturan agar tidak pernah terduplikasi di system prompt.
TOXIC_RULE_MARKER = "ATURAN MUTLAK"

TOXIC_RULE_TEXT = (
    "ATURAN MUTLAK: Jika pesan pengguna mengandung kata-kata kasar, makian, "
    "atau hinaan (contoh: bodoh, goblok, dll), kamu DILARANG memberikan sapaan "
    "atau menawarkan bantuan. Kamu WAJIB merespons HANYA dengan output JSON "
    'persis seperti ini: {"intent": "toxic"}.'
)


def ensure_toxic_rule_in_prompts():
    """Pastikan ATURAN MUTLAK deteksi toxic ada di system prompt SEMUA agent.

    Dipanggil sekali saat aplikasi start (lihat app.py): setiap baris di
    agent_configs yang system_prompt-nya belum memuat marker "ATURAN MUTLAK"
    otomatis ditambahkan aturan tersebut (pemisah double newline). Commit
    hanya dilakukan bila memang ada perubahan — idempoten dan aman dipanggil
    berulang (termasuk oleh reloader Flask debug / multi-worker gunicorn).
    """
    session = SessionLocal()
    updated = 0
    try:
        agents = session.query(AgentConfig).all()
        for agent in agents:
            prompt = agent.system_prompt or ""
            if TOXIC_RULE_MARKER in prompt:
                continue
            if prompt.strip():
                agent.system_prompt = f"{prompt.rstrip()}\n\n{TOXIC_RULE_TEXT}"
            else:
                agent.system_prompt = TOXIC_RULE_TEXT
            updated += 1
        if updated:
            session.commit()
            print(f"[OK] Aturan toxic ditambahkan ke {updated} system prompt agent.")
        else:
            print("[OK] Semua system prompt sudah memuat aturan toxic — dilewati.")
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal memasang aturan toxic ke system prompt: {e}")
    finally:
        session.close()


def create_new_agent_config(agent_id: str, name: str, telegram_token: str = None):
    """Sisipkan agent brand-new dengan pengaturan AI default.

    Dipakai endpoint POST /api/agents (Admin Panel) untuk menambah agent
    tanpa menyentuh kode. agent_id harus unik; model default otomatis
    didaftarkan ke models_agent agar FK model_name valid.
    """
    session = SessionLocal()
    try:
        agent_id = (agent_id or "").strip()
        if not agent_id:
            return {"status": "failed", "message": "agent_id wajib diisi."}
        if session.query(AgentConfig).filter_by(agent_id=agent_id).first():
            return {
                "status": "failed",
                "message": f"Agent '{agent_id}' sudah terdaftar di database.",
            }

        # Pastikan model default terdaftar (FK models_agent.agent_name)
        default_model = "gemini-3.1-flash-lite"
        if not (
            session.query(ModelAgent)
            .filter_by(agent_name=default_model)
            .first()
        ):
            session.add(ModelAgent(agent_name=default_model))
            session.flush()

        session.add(AgentConfig(
            agent_id=agent_id,
            name=(name or agent_id).strip(),
            telegram_token=(telegram_token or "").strip() or None,
            is_active=True,
            provider="google",
            model_name=default_model,
            system_prompt=(
                "Kamu adalah asisten virtual yang ramah dan membantu. "
                "Jawab pertanyaan pengguna secara ringkas dan jelas "
                "menggunakan Bahasa Indonesia."
            ),
            temperature=0.3,
        ))
        session.commit()
        print(f"✓ Agent '{agent_id}' berhasil dibuat.")
        return {
            "status": "success",
            "agent_id": agent_id,
            "message": f"Agent '{agent_id}' berhasil dibuat dengan pengaturan default.",
        }
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        session.close()


def check_order_status(invoice_number: str):
    """Tool bot CS: cek status pesanan + pembayaran berdasarkan nomor invoice.
    Dipakai untuk menangani pertanyaan 'pesanan saya bagaimana?' / keluhan."""
    session = SessionLocal()
    try:
        order = (
            session.query(Order)
            .filter_by(invoice_number=invoice_number.strip())
            .first()
        )
        if not order:
            return {
                "status": "failed",
                "message": f"Nomor invoice '{invoice_number}' tidak ditemukan.",
            }

        payment_status = order.payment.status if order.payment else "unpaid"
        items = [
            f"{i.qty}x {i.product.name}" if i.product else f"{i.qty}x produk #{i.product_id}"
            for i in order.items
        ]
        return {
            "status": "success",
            "invoice_number": order.invoice_number,
            "order_status": order.status,
            "payment_status": payment_status,
            "total_amount": float(order.total_amount),
            "items": items,
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "message": (
                f"Order {order.invoice_number}: status pesanan '{order.status}', "
                f"status pembayaran '{payment_status}'."
            ),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        session.close()


def is_user_in_manual_mode(platform_id: str, channel: str = CHANNEL_TELEGRAM) -> bool:
    """True bila user (channel + platform_id) sedang dalam mode manual (Human
    Takeover). Dipakai bot/webhook untuk memutuskan apakah pesan perlu
    dijawab AI atau diabaikan. Pemanggil Telegram lama tetap kompatibel:
    platform_id = chat ID (channel default 'telegram').
    """
    session = SessionLocal()
    try:
        user = (
            session.query(User)
            .filter_by(channel=channel, platform_id=str(platform_id))
            .first()
        )
        return bool(user and user.is_manual_mode)
    except Exception as e:
        print(f"✗ Gagal cek mode manual: {e}")
        return False
    finally:
        session.close()


def is_user_blocked(platform_id: str, channel: str = CHANNEL_TELEGRAM) -> bool:
    """True bila user telah diblokir permanen (3-Strike Rule bahasa toxic).

    Dipakai webhook sebagai gatekeeper paling awal: user yang diblokir
    diabaikan total (tanpa balasan, tanpa AI). Error database sengaja
    fail-open (return False) mengikuti pola is_user_in_manual_mode —
    proses bot jangan berhenti hanya karena pemeriksaan blokir gagal.
    """
    session = SessionLocal()
    try:
        user = (
            session.query(User)
            .filter_by(channel=channel, platform_id=str(platform_id))
            .first()
        )
        return bool(user and user.is_blocked)
    except Exception as e:
        print(f"✗ Gagal cek status blokir user: {e}")
        return False
    finally:
        session.close()


def set_user_blocked(
    platform_id: str, blocked: bool = True, channel: str = CHANNEL_TELEGRAM
) -> bool:
    """Set status blokir permanen user (3-Strike Rule) di tabel users.
    Baris user belum ada -> dibuat dulu. Mengembalikan True bila sukses."""
    session = SessionLocal()
    try:
        user = (
            session.query(User)
            .filter_by(channel=channel, platform_id=str(platform_id))
            .first()
        )
        if user is None:
            user = User(
                channel=channel,
                platform_id=str(platform_id),
                telegram_id=str(platform_id) if channel == CHANNEL_TELEGRAM else None,
                is_blocked=blocked,
            )
            session.add(user)
        else:
            user.is_blocked = blocked
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        print(f"✗ Gagal mengubah status blokir user: {e}")
        return False
    finally:
        session.close()


def get_agent_telegram_token(agent_id: str):
    """Ambil token Telegram milik agent langsung dari database.

    Menggantikan sumber token dari file .env: superadmin mengisi token
    lewat Admin Panel (agent_configs.telegram_token). Mengembalikan None
    bila agent tidak ada atau token belum diisi/kosong.
    """
    session = SessionLocal()
    try:
        agent = session.query(AgentConfig).filter_by(agent_id=agent_id).first()
        if agent is None or not agent.telegram_token:
            return None
        return agent.telegram_token.strip() or None
    finally:
        session.close()


def is_agent_active(agent_id: str) -> bool:
    """True bila agent terdaftar dan berstatus aktif (agent_configs.is_active).

    Dipakai bot pada SETIAP pesan: bila False, bot membalas pesan sopan
    'layanan offline' tanpa memanggil AI. Baris agent yang hilang dianggap
    non-aktif; error database sengaja fail-open (return True) mengikuti
    pola is_user_in_manual_mode — bila DB memang bermasalah, panggilan AI
    berikutnya akan gagal dengan pesan kendala standar.
    """
    session = SessionLocal()
    try:
        agent = session.query(AgentConfig).filter_by(agent_id=agent_id).first()
        return bool(agent and agent.is_active)
    except Exception as e:
        print(f"✗ Gagal cek status aktif agent: {e}")
        return True
    finally:
        session.close()


# =====================================================================
# LOG PEMAKAIAN AI (menu "AI Usage" Admin Panel)
# Satu baris ai_usage_logs per balasan AI yang berhasil dibuat.
# Harga Gemini Flash per 1 juta token (USD, kurs Rp 16.000):
#   input  $0.075 -> Rp 1.200   |   output $0.30 -> Rp 4.800
# =====================================================================
AI_COST_PER_1M_INPUT = 1200.0
AI_COST_PER_1M_OUTPUT = 4800.0


def log_ai_usage(agent_id: str, platform_id: str, model_name: str,
                 input_tokens: int, output_tokens: int) -> None:
    """Catat pemakaian token satu balasan AI beserta estimasi biayanya.

    Best-effort: kegagalan logging TIDAK boleh menggagalkan balasan bot,
    jadi exception ditelan setelah dicetak ke konsol.
    """
    input_tokens = int(input_tokens or 0)
    output_tokens = int(output_tokens or 0)
    total_cost = (
        (input_tokens / 1_000_000) * AI_COST_PER_1M_INPUT
        + (output_tokens / 1_000_000) * AI_COST_PER_1M_OUTPUT
    )
    session = SessionLocal()
    try:
        session.add(AiUsageLog(
            agent_id=agent_id,
            platform_id=platform_id,
            model_name=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_cost=total_cost,
        ))
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"[AI USAGE] Gagal mencatat pemakaian token: {e}")
    finally:
        session.close()


# Folder file log audit DCB — rotasi harian, nama file = tanggal lokal
# (YYYY-MM-DD.log); tiap baris di dalamnya memuat date-time lengkap.
# Lokasi <root proyek>/logs/dcb/ (root = induk folder my_agent) dan
# masuk .gitignore/.dockerignore karena isinya memuat PIN pelanggan.
DCB_LOG_DIR = Path(__file__).resolve().parent.parent / "logs" / "dcb"


def _write_dcb_log_file(entry: dict) -> None:
    """Tambah SATU baris JSON ke file log harian logs/dcb/YYYY-MM-DD.log.

    Nama file mengikuti TANGGAL lokal hari ini (rotasi harian — trail
    audit per hari tetap satu file walau server restart berkali-kali),
    sedangkan date-time lengkap tercantum di dalam tiap baris (JSONL —
    satu baris JSON per hit, mudah dibaca & di-parse ulang). Best-effort:
    kegagalan tulis file tidak boleh menggagalkan tool — cukup dicetak
    ke konsol.
    """
    try:
        DCB_LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_path = DCB_LOG_DIR / f"{datetime.now().strftime('%Y-%m-%d')}.log"
        with open(file_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[DCB AUDIT] Gagal menulis file log: {e}")


def log_dcb_api_call(tool_name: str, endpoint: str, request_payload,
                     http_status, response_body: str, duration_ms: int,
                     success: bool, error_message: str = None,
                     agent_id: str = None, platform_id: str = None,
                     channel: str = None) -> None:
    """Catat SATU hit HTTP nyata ke API DCB (audit) ke DUA tempat:

    1. File harian  : logs/dcb/YYYY-MM-DD.log (JSONL, nama file = tanggal)
    2. Tabel DB     : dcb_api_logs (bisa di-query / endpoint admin)

    Dipanggil helper _dcb_post (app.py) untuk setiap panggilan
    check-status/unsub — sukses maupun gagal (timeout/koneksi ditolak
    tercatat dengan http_status NULL). Best-effort: kegagalan logging
    TIDAK boleh menggagalkan jalannya tool, exception ditelan setelah
    dicetak ke konsol.
    """
    try:
        payload_str = json.dumps(request_payload, ensure_ascii=False) \
            if request_payload is not None else None
    except (TypeError, ValueError):
        payload_str = str(request_payload)

    # 1. File harian dulu (independen dari DB — tetap terekam walau DB down)
    _write_dcb_log_file({
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tool_name": tool_name,
        "endpoint": endpoint,
        "request_payload": request_payload,
        "http_status": http_status,
        "response_body": (response_body or "")[:2000] or None,
        "duration_ms": duration_ms,
        "success": bool(success),
        "error_message": error_message,
        "agent_id": agent_id,
        "platform_id": platform_id,
        "channel": channel,
    })

    # 2. Tabel DB
    session = SessionLocal()
    try:
        session.add(DcbApiLog(
            tool_name=tool_name,
            endpoint=endpoint,
            request_payload=payload_str,
            http_status=int(http_status) if http_status is not None else None,
            response_body=(response_body or "")[:2000] or None,
            duration_ms=int(duration_ms) if duration_ms is not None else None,
            success=bool(success),
            error_message=error_message,
            agent_id=agent_id,
            platform_id=platform_id,
            channel=channel,
        ))
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"[DCB AUDIT] Gagal mencatat log API: {e}")
    finally:
        session.close()


def get_dcb_config(agent_id: str = "cs_agent") -> dict:
    """Baca konfigurasi koneksi API DCB milik agent dari agent_configs.

    Sumber tunggal konfigurasi DCB kini kolom dcb_base_url /
    dcb_auth_username / dcb_auth_password (pindahan dari .env — instruksi
    PROMPT.md). Return dict berisi None untuk nilai yang belum diisi
    superadmin; pemanggil (_dcb_post) wajib menolak request bila tak
    lengkap alih-alih diam-diam memakai default.
    """
    session = SessionLocal()
    try:
        agent = session.query(AgentConfig).filter_by(agent_id=agent_id).first()
        if agent is None:
            return {"base_url": None, "username": None, "password": None}
        return {
            "base_url": (agent.dcb_base_url or "").strip() or None,
            "username": (agent.dcb_auth_username or "").strip() or None,
            "password": (agent.dcb_auth_password or "").strip() or None,
        }
    finally:
        session.close()


def get_dcb_api_logs(limit: int = 100) -> list:
    """Log audit API DCB terbaru (DESC) untuk endpoint admin."""
    session = SessionLocal()
    try:
        rows = (session.query(DcbApiLog)
                .order_by(DcbApiLog.created_at.desc(), DcbApiLog.id.desc())
                .limit(int(limit))
                .all())
        return [
            {
                "id": r.id,
                "tool_name": r.tool_name,
                "endpoint": r.endpoint,
                "request_payload": r.request_payload,
                "http_status": r.http_status,
                "response_body": r.response_body,
                "duration_ms": r.duration_ms,
                "success": r.success,
                "error_message": r.error_message,
                "agent_id": r.agent_id,
                "platform_id": r.platform_id,
                "channel": r.channel,
                "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                if r.created_at else None,
            }
            for r in rows
        ]
    finally:
        session.close()


def get_ai_usage_summary() -> dict:
    """Ringkasan pemakaian AI: total token & estimasi biaya bulan ini,
    plus jumlah balasan AI hari ini."""
    session = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

        month_row = (
            session.query(
                func.coalesce(
                    func.sum(AiUsageLog.input_tokens + AiUsageLog.output_tokens), 0
                ),
                func.coalesce(func.sum(AiUsageLog.total_cost), 0.0),
            )
            .filter(AiUsageLog.created_at >= start_of_month)
            .one()
        )
        chats_today = (
            session.query(func.count(AiUsageLog.id))
            .filter(AiUsageLog.created_at >= start_of_day)
            .scalar()
        )
        return {
            "total_tokens_this_month": int(month_row[0] or 0),
            "total_cost_this_month": float(month_row[1] or 0.0),
            "total_conversations_today": int(chats_today or 0),
        }
    finally:
        session.close()


def get_dashboard_charts(agent_id: str | None = None, start_dt=None, end_dt=None) -> dict:
    """Dua dataset chart dashboard (satu panggilan /api/dashboard/charts):

    1. models — RINCIAN HARIAN biaya AI per model dari ai_usage_logs:
       labels = daftar tanggal, datasets = satu baris per model dengan
       biaya harian yang selaras urutan labels. Rentang mengikuti filter
       (start_dt..end_dt); default: bulan berjalan.
    2. users  — jumlah pelanggan unik per hari (dihitung dari DISTINCT
       platform_id di chat_histories; hari tanpa chat = 0). Rentang
       custom bila difilter; default: 7 hari terakhir.
    `agent_id` opsional membatasi kedua dataset pada satu agent.
    """
    session = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # ---- 1. Rincian harian biaya AI per model ---------------------
        m_start = start_dt or start_of_month
        m_end = end_dt or now
        # Amankan chart dari rentang ekstrem: tampilkan maks 62 hari terakhir
        if (m_end - m_start).days > 62:
            m_start = m_end - timedelta(days=62)

        cost_query = (
            session.query(
                func.date(AiUsageLog.created_at).label("day"),
                AiUsageLog.model_name,
                func.coalesce(func.sum(AiUsageLog.total_cost), 0.0),
            )
            .filter(
                AiUsageLog.created_at >= m_start,
                AiUsageLog.created_at <= m_end,
            )
        )
        if agent_id:
            cost_query = cost_query.filter(AiUsageLog.agent_id == agent_id)
        cost_rows = (
            cost_query.group_by(func.date(AiUsageLog.created_at), AiUsageLog.model_name)
            .order_by(func.date(AiUsageLog.created_at))
            .all()
        )

        # Kerangka tanggal lengkap agar hari tanpa pemakaian = 0
        day_labels = []
        cursor = m_start.date()
        while cursor <= m_end.date():
            day_labels.append(cursor)
            cursor += timedelta(days=1)

        cost_map = {}  # (date, model) -> biaya
        model_totals = {}  # model -> total biaya (untuk urutan dataset)
        for day, model_name, cost in cost_rows:
            cost_map[(day, model_name)] = float(cost or 0.0)
            model_totals[model_name] = model_totals.get(model_name, 0.0) + float(cost or 0.0)

        # Model diurutkan biaya terbesar dulu; dataset selaras dg labels
        ordered_models = sorted(model_totals, key=lambda m: model_totals[m], reverse=True)
        chart_models = {
            "labels": [d.strftime("%d %b") for d in day_labels],
            "datasets": [
                {
                    "model": m,
                    "values": [cost_map.get((d, m), 0.0) for d in day_labels],
                }
                for m in ordered_models
            ],
        }

        # ---- 2. Pelanggan unik per hari -------------------------------
        u_start = start_dt or (now - timedelta(days=6)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        u_end = end_dt or now
        if (u_end - u_start).days > 62:
            u_start = u_end - timedelta(days=62)

        user_query = (
            session.query(
                func.date(ChatHistory.created_at).label("day"),
                func.count(distinct(User.platform_id)),
            )
            .join(User, User.id == ChatHistory.user_id)
            .filter(
                ChatHistory.created_at >= u_start,
                ChatHistory.created_at <= u_end,
            )
        )
        if agent_id:
            user_query = user_query.filter(ChatHistory.agent_id == agent_id)
        user_rows = user_query.group_by(func.date(ChatHistory.created_at)).all()

        count_by_day = {str(r.day): int(r[1] or 0) for r in user_rows}
        user_labels, user_values = [], []
        cursor = u_start.date()
        while cursor <= u_end.date():
            user_labels.append(cursor.strftime("%d %b"))
            user_values.append(count_by_day.get(cursor.isoformat(), 0))
            cursor += timedelta(days=1)

        return {
            "models": chart_models,
            "users": {"labels": user_labels, "values": user_values},
        }
    finally:
        session.close()


def get_ai_usage_logs(
    limit: int = 100,
    page: int | None = None,
    per_page: int = 10,
    start_dt=None,
    end_dt=None,
):
    """Log pemakaian AI, terbaru di atas.

    Tanpa `page`: `limit` baris terbaru (perilaku lama, kompatibel).
    Dengan `page`: paginasi `per_page` baris/halaman —
    kembalikan (items, meta) dengan meta page/per_page/total/total_pages.
    `start_dt`/`end_dt` (datetime UTC) opsional membatasi rentang
    `created_at` — dipakai filter tanggal halaman AI Usage.
    """
    session = SessionLocal()
    try:
        query = (
            session.query(
                AiUsageLog,
                User.username.label("real_username"),
                User.channel.label("user_channel"),
            )
            # Outerjoin utk menampilkan nomor WA asli (bukan LID internal):
            # users.platform_id UNIQUE -> join 1:1, paginasi tetap akurat.
            .outerjoin(User, User.platform_id == AiUsageLog.platform_id)
            .order_by(AiUsageLog.created_at.desc(), AiUsageLog.id.desc())
        )
        if start_dt is not None:
            query = query.filter(AiUsageLog.created_at >= start_dt)
        if end_dt is not None:
            query = query.filter(AiUsageLog.created_at <= end_dt)

        meta = None
        if page is not None:
            per_page = min(max(int(per_page), 1), 100)
            page = max(int(page), 1)
            total = query.count()
            meta = {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page,
            }
            query = query.offset((page - 1) * per_page).limit(per_page)
        else:
            query = query.limit(int(limit))

        rows = query.all()
        items = [
            {
                "id": log.id,
                "agent_id": log.agent_id,
                "platform_id": log.platform_id,
                # Nomor WA asli hasil resolve LID (kolom username users) +
                # channel — dipakai frontend utk menampilkan kontak rapi.
                "username": real_username,
                "channel": user_channel,
                "model_name": log.model_name,
                "input_tokens": log.input_tokens,
                "output_tokens": log.output_tokens,
                "total_cost": float(log.total_cost or 0.0),
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for (log, real_username, user_channel) in rows
        ]
        return (items, meta) if meta is not None else items
    finally:
        session.close()


if __name__ == "__main__":
    seed_pulsa_agent()



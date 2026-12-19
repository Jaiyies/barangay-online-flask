from flask import Flask, abort, render_template, request, redirect, url_for, session, flash, jsonify, send_file, send_from_directory
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from html import escape as _html_escape
import mysql.connector
from werkzeug.security import check_password_hash, generate_password_hash
from functools import wraps
import os
import re
import time
import datetime
import random
import secrets
import qrcode
import io
import base64
import uuid
import certifi
import requests
import cloudinary
import cloudinary.uploader
import cloudinary.utils
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv

# ============ LOAD ENVIRONMENT VARIABLES ============
load_dotenv()

# Philippine time para sa queue numbers at "3 days before" rule (UTC ang Render)
os.environ.setdefault('TZ', 'Asia/Manila')
if hasattr(time, 'tzset'):
    time.tzset()

# Render nagse-set ng RENDER_EXTERNAL_URL automatically; BASE_URL ang may priority.
BASE_URL = (os.getenv('BASE_URL') or os.getenv('RENDER_EXTERNAL_URL') or 'http://127.0.0.1:5000').rstrip('/')

def safe_check_password(pw_hash, password):
    """check_password_hash na hindi nagcre-crash kapag NULL ang password (Google-only account)."""
    if not pw_hash:
        return False
    return check_password_hash(pw_hash, password)


app = Flask(__name__)

app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # 10MB upload limit
app.secret_key = os.getenv('SECRET_KEY')
if not app.secret_key:
    raise RuntimeError(
        "SECRET_KEY is not set! Set it in Render Dashboard > Environment Variables."
    )

app.config.update(
    SESSION_COOKIE_SECURE=BASE_URL.startswith('https'),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
)

PROFILE_OTP_TTL = 300

def esc(v):
    """HTML-escape any user-supplied value (safe for None / non-str)."""
    return '' if v is None else _html_escape(str(v))

def blank_to_none(v):
    if isinstance(v, str):
        v = v.strip()
    return v if v not in ('', None) else None

NULLABLE_COLS = {'dob', 'signature_date'}

from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=["2000 per day", "500 per hour"],  # 👈 TINAASAN
    default_limits_exempt_when=lambda: request.endpoint == 'static'  # 👈 EXEMPT STATIC
)

# ============ CLOUDINARY SETUP ============
cloudinary.config(
    cloud_name=os.getenv('CLOUDINARY_CLOUD_NAME'),
    api_key=os.getenv('CLOUDINARY_API_KEY'),
    api_secret=os.getenv('CLOUDINARY_API_SECRET'),
    secure=True
)
USE_CLOUDINARY = all([
    os.getenv('CLOUDINARY_CLOUD_NAME'),
    os.getenv('CLOUDINARY_API_KEY'),
    os.getenv('CLOUDINARY_API_SECRET'),
])

@app.route('/google6ff344bfd1260c05.html')
def google_verify():
    return "google-site-verification: google6ff344bfd1260c05.html", 200, {'Content-Type': 'text/html'}

@app.route('/robots.txt')
def robots_txt():
    return "User-agent: *\nDisallow: /\n", 200, {'Content-Type': 'text/plain'}


@app.after_request
def add_security_headers(response):
    # Ito ang pinaka-hardcore na header
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'

    # BAGONG DAGDAG: Anti-Back Button Cache Control
    if request.endpoint and 'static' not in request.endpoint:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0, private'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'

    return response

# ============ GOOGLE OAUTH SETUP ============
oauth = OAuth(app)
google = oauth.register(
    name='google',
    client_id=os.getenv('GOOGLE_CLIENT_ID'),
    client_secret=os.getenv('GOOGLE_CLIENT_SECRET'),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={
        'scope': 'openid email profile',
        'prompt': 'select_account'   # 👈 ITO ANG SUSI
    }
)

# ============================================================
# EMAIL HELPER FUNCTION
# ============================================================
def send_email(to_email, subject, body_html):
    """Send email via Brevo API. Returns True if success, False if failed."""
    try:
        r = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": os.getenv('BREVO_API_KEY', ''),
                "content-type": "application/json",
                "accept": "application/json",
            },
            json={
                "sender": {
                    "name": "Barangay Sto. Nino",
                    "email": os.getenv('MAIL_SENDER_EMAIL', ''),
                },
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": body_html,
            },
            timeout=15,
        )
        if r.status_code >= 400:
            print(f"Email failed to {to_email}: {r.status_code} {r.text}")
            return False
        print(f"Email sent to {to_email}: {subject}")
        return True
    except Exception as e:
        print(f"Email failed to {to_email}: {str(e)}")
        return False

# ============================================================
# RBAC DECORATORS
# ============================================================
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please login first.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def role_required(*allowed_roles):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('Please login first.', 'warning')
                return redirect(url_for('login'))
            if session.get('role') not in allowed_roles:
                flash('Unauthorized access.', 'danger')
                role = session.get('role')
                if role == 'head_admin':
                    return redirect(url_for('head_admin_dashboard'))
                elif role == 'admin_documents':
                    return redirect(url_for('sec_admin_dashboard'))
                elif role == 'admin_court_1':
                    return redirect(url_for('court1_dashboard'))
                elif role == 'admin_court_2':
                    return redirect(url_for('court2_dashboard'))
                elif role == 'admin_court_3':
                    return redirect(url_for('court3_dashboard'))
                elif role == 'admin_court_4':
                    return redirect(url_for('court4_dashboard'))
                return redirect(url_for('login'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# ============================================================
# ROLE DEFINITIONS
# ============================================================
ADMIN_ROLES = ['head_admin', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4', 'admin_documents']
COURT_ROLES = ['admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4']
ALL_ROLES = ['resident', 'head_admin', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4', 'admin_documents']

# ============================================================
# COURT CONFIGURATION
# ============================================================
COURT_CONFIG = {
    'admin_court_1': {
        'venue': 'Sto. Nino Sports Complex',
        'dashboard_template': 'admin/admin_court1_dashboard.html',
        'calendar_template': 'admin/admin_court1_calendar.html',
        'pending_template': 'admin/admin_court1_pending.html',
        'reviewed_template': 'admin/admin_court1_reviewed.html',
        'label': 'Court 1',
        'icon': 'fa-building',
        'subtitle': 'Sto. Nino Sports Complex'
    },
    'admin_court_2': {
        'venue': 'Sto. Nino Basketball Court',
        'dashboard_template': 'admin/admin_court2_dashboard.html',
        'calendar_template': 'admin/admin_court2_calendar.html',
        'pending_template': 'admin/admin_court2_pending.html',
        'reviewed_template': 'admin/admin_court2_reviewed.html',
        'label': 'Court 2',
        'icon': 'fa-basketball-ball',
        'subtitle': 'Sto. Nino Basketball Court'
    },
    'admin_court_3': {
        'venue': 'Sampaguita Covered Court',
        'dashboard_template': 'admin/admin_court3_dashboard.html',
        'calendar_template': 'admin/admin_court3_calendar.html',
        'pending_template': 'admin/admin_court3_pending.html',
        'reviewed_template': 'admin/admin_court3_reviewed.html',
        'label': 'Court 3',
        'icon': 'fa-tree',
        'subtitle': 'Sampaguita Covered Court'
    },
    'admin_court_4': {
        'venue': '2nd Street Covered Court',
        'dashboard_template': 'admin/admin_court4_dashboard.html',
        'calendar_template': 'admin/admin_court4_calendar.html',
        'pending_template': 'admin/admin_court4_pending.html',
        'reviewed_template': 'admin/admin_court4_reviewed.html',
        'label': 'Court 4',
        'icon': 'fa-road',
        'subtitle': '2nd Street Covered Court'
    }
}

# ============================================================
# FILE UPLOAD CONFIGURATION
# ============================================================
UPLOAD_FOLDER = 'uploads'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'doc', 'docx'}
IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}

if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def save_uploaded_file(file):
    if file and file.filename:
        if not allowed_file(file.filename):
            return None
        ext = file.filename.rsplit('.', 1)[1].lower()
        base = uuid.uuid4().hex
        new_filename = f"{base}.{ext}"   # ito ang sine-save sa DB

        if USE_CLOUDINARY:
            try:
                file.stream.seek(0)
                if ext in IMAGE_EXTS:
                    # Image: walang extension sa public_id
                    cloudinary.uploader.upload(
                        file.stream,
                        public_id=base,
                        resource_type='image',
                        type='upload',
                        overwrite=False
                    )
                else:
                    # PDF/DOC/DOCX: raw, may extension sa public_id
                    cloudinary.uploader.upload(
                        file.stream,
                        public_id=new_filename,
                        resource_type='raw',
                        type='upload',
                        overwrite=False
                    )
                return new_filename
            except Exception as e:
                print(f"Cloudinary upload error: {e}")
                return None

        filepath = os.path.join(UPLOAD_FOLDER, new_filename)
        file.save(filepath)
        return new_filename
    return None


def signed_file_url(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext in IMAGE_EXTS:
        base = filename.rsplit('.', 1)[0]
        url, _ = cloudinary.utils.cloudinary_url(
            base, resource_type='image', type='upload',
            format=ext, sign_url=True, secure=True)
    else:
        url, _ = cloudinary.utils.cloudinary_url(
            filename, resource_type='raw', type='upload',
            sign_url=True, secure=True)
    return url


@app.route('/uploads/<filename>')
@login_required
def uploaded_file(filename):
    if '..' in filename or '/' in filename or '\\' in filename:
        abort(404)
    
    # ✅ I-CHECK KUNG ALLOWED EXTENSION (para hindi makapasok ang .env, .py, etc.)
    if not allowed_file(filename):
        abort(403, description="File type not allowed")
    
    if USE_CLOUDINARY:
        return redirect(signed_file_url(filename))
        
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    if not os.path.exists(filepath):
        abort(404)
    return send_from_directory(UPLOAD_FOLDER, filename)


# ============================================================
# SIGNED URL API (ADMIN SIDE ONLY)
# ============================================================
@app.route('/api/file-url/<path:filename>')
@login_required
def api_file_url(filename):
    # 🚨 ITO ANG BANTAY: Pag resident ang nag-access, i-block agad!
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'error': 'Unauthorized. Admin only.'}), 403

    if '..' in filename or filename.startswith('/'):
        return jsonify({'error': 'Invalid filename'}), 400

    # ✅ IDAGDAG ITO: I-check kung allowed extension
    if not allowed_file(filename):
        return jsonify({'error': 'File type not allowed'}), 403

    if USE_CLOUDINARY:
        try:
            return jsonify({'success': True, 'url': signed_file_url(filename)})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    return jsonify({'success': True, 'url': f'/uploads/{filename}'})

# ============================================================
# HOME/INDEX ROUTE
# ============================================================

@app.route('/')
def index():
    # LAGING login page, walang session check
    return redirect(url_for('login'))

# ============================================================
# DATABASE CONNECTION
# ============================================================
def get_db():
    config = {
        'host': os.getenv('DB_HOST', '127.0.0.1'),
        'port': int(os.getenv('DB_PORT', 3306)),
        'user': os.getenv('DB_USER', 'root'),
        'password': os.getenv('DB_PASSWORD', ''),
        'database': os.getenv('DB_NAME', 'barangay_online_services'),
        'connection_timeout': 20,
        'time_zone': '+08:00',
    }
    # Para sa TiDB Cloud: kailangan ng TLS
    if os.getenv('DB_SSL') == '1':
        config['use_pure'] = True
        config['ssl_ca'] = certifi.where()
        config['ssl_verify_cert'] = True
        config['ssl_verify_identity'] = True
    return mysql.connector.connect(**config)

def generate_qr_token():
    return secrets.token_urlsafe(32)

def generate_qr_base64(data_text):
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(data_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    return base64.b64encode(buffered.getvalue()).decode()

def is_maintenance_mode():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT maintenance_mode FROM system_config WHERE id = 1")
        config = cursor.fetchone()
        return bool(config['maintenance_mode']) if config else False
    except:
        return False
    finally:
        conn.close()

# ============================================================
# QR CODE IMAGE ROUTE
# ============================================================
@app.route('/generate-qr/<string:token>')
@limiter.limit("10 per minute")
def generate_qr_image(token):
    # ✅ I-VALIDATE ANG TOKEN FORMAT (proteksyon laban sa garbage/abuse)
    if not token or len(token) < 20 or len(token) > 100:
        abort(400, description="Invalid QR token length")
    if not all(c.isalnum() or c in '-_' for c in token):
        abort(400, description="Invalid QR token format")

    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(token)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    buffered.seek(0)
    return send_file(buffered, mimetype='image/png')

# ============================================================
# NOTIFICATION HELPER FUNCTIONS
# ============================================================
def create_notification(user_id, title, message, notif_type, link=None):
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO notifications (user_id, title, message, notification_type, link)
            VALUES (%s, %s, %s, %s, %s)
        """, (user_id, title, message, notif_type, link))
        conn.commit()
        return True
    except Exception as e:
        print(f"Notification error: {e}")
        return False
    finally:
        conn.close()

def notify_role(roles, title, message, notif_type, link=None):
    if not roles:
        return []
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        placeholders = ','.join(['%s'] * len(roles))
        cursor.execute(
            f"SELECT id, email, first_name FROM users WHERE role IN ({placeholders})",
            tuple(roles)
        )
        admins = cursor.fetchall()
    finally:
        conn.close()
    for admin in admins:
        create_notification(admin['id'], title, message, notif_type, link)
    return admins

def get_court_role_by_venue(venue):
    venue_mapping = {
        'Sto. Nino Sports Complex': 'admin_court_1',
        'Sto. Nino Basketball Court': 'admin_court_2',
        'Sampaguita Covered Court': 'admin_court_3',
        '2nd Street Covered Court': 'admin_court_4',
    }
    return venue_mapping.get(venue)

def send_admin_notification_email(recipient_email, subject, title, message,
                                   reference_no=None, applicant_name=None,
                                   action_type='new'):
    title = esc(title)
    message = esc(message)
    reference_no = esc(reference_no) if reference_no else reference_no
    applicant_name = esc(applicant_name) if applicant_name else applicant_name

    if action_type == 'new':
        icon = '🔔'
        header_text = 'New Request Received'
    elif action_type == 'approved':
        icon = '✅'
        header_text = 'Request Approved'
    else:
        icon = '❌'
        header_text = 'Request Rejected'

    body_html = f"""
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
            <tr><td align="center">
                <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                            <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">{icon}</div>
                            <h1 style="margin:0;color:#fff;font-size:22px;">{header_text}</h1>
                            <p style="margin:6px 0 0;color:#c9d6f0;font-size:11px;letter-spacing:2px;text-transform:uppercase;">Barangay Sto. Nino Admin</p>
                        </td>
                    </tr>
                    <tr>
                        <td style="padding:35px 40px;">
                            <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">{title}</h2>
                            <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">{message}</p>
                            {f'<p style="margin:0 0 10px;color:#334155;font-size:14px;"><strong>Reference:</strong> {reference_no}</p>' if reference_no else ''}
                            {f'<p style="margin:0 0 10px;color:#334155;font-size:14px;"><strong>Applicant:</strong> {applicant_name}</p>' if applicant_name else ''}
                            <table width="100%" style="margin:25px 0 10px;">
                                <tr><td align="center">
                                   <a href="{BASE_URL}/login" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a,#228b54);color:#fff;padding:14px 40px;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">
                                        Login to Admin Panel
                                    </a>
                                </td></tr>
                            </table>
                        </td>
                    </tr>
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:20px;text-align:center;">
                            <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                        </td>
                    </tr>
                </table>
            </td></tr>
        </table>
    </body>
    </html>
    """
    return send_email(recipient_email, subject, body_html)

# ============================================================
# QUEUE NUMBER GENERATOR
# ============================================================
def get_next_queue_number(table_name, venue=None):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    today = datetime.date.today()
    try:
        if table_name == 'event_permits':
            if venue:
                cursor.execute("""
                    SELECT COALESCE(MAX(CAST(SUBSTRING(queuing_number, LOCATE('-Q', queuing_number) + 2) AS UNSIGNED)), 0) as max_num
                    FROM event_permits
                    WHERE DATE(requested_at) = %s AND venue = %s
                """, (today, venue))
                count = int(cursor.fetchone()['max_num'] or 0) + 1
                court_role = get_court_role_by_venue(venue)
                court_num = court_role.replace('admin_court_', '') if court_role else '0'
                return f"C{court_num}-Q{count:03d}"
            else:
                cursor.execute("""
                    SELECT COUNT(*) as total FROM event_permits
                    WHERE DATE(requested_at) = %s
                """, (today,))
                count = (cursor.fetchone()['total'] or 0) + 1
                return f"Q-{count:03d}"
        else:
            cursor.execute("""
                SELECT COUNT(*) as total FROM document_requests
                WHERE DATE(created_at) = %s
            """, (today,))
            count = (cursor.fetchone()['total'] or 0) + 1
            return f"Q-{count:03d}"
    finally:
        conn.close()

# ============================================================
# MAINTENANCE MODE CHECKER
# ============================================================
# ============================================================
# ANTI-BACK BUTTON PROTECTION (CACHE + SESSION LOCK)
# ============================================================

# 1. CACHE CONTROL (Pinipigilan ang browser i-save ang page sa memory)
@app.after_request
def prevent_back_button_cache(response):
    protected_endpoints = [
        'dashboard', 'my_requests', 'my_request', 'request_document',
        'request_document_post', 'submit_document_request', 'apply_permit',
        'apply_permit_post', 'profile', 'user_settings', 'events_calendar',
        'head_admin_dashboard', 'sec_admin_dashboard',
        'court1_dashboard', 'court2_dashboard', 'court3_dashboard', 'court4_dashboard',
        'admin_documents', 'admin_events', 'user_management', 'admin_management',
        'announcements', 'user_announcements', 'admin_view_announcements',
        'admin_documents_clearance', 'admin_documents_indigency', 
        'admin_documents_residency', 'admin_documents_ready',
        'head_admin_all_documents', 'head_admin_events', 'admin_activity_logs'
    ]
    
    if request.endpoint in protected_endpoints:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0, private'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        response.headers['Vary'] = 'Cookie'
        
    return response


# 2. HARDCORE SESSION LOCK + MAINTENANCE CHECK (PINAGSAMA)
@app.before_request
def block_browser_navigation_and_maintenance():
    # --- PART A: PUBLIC PAGES (Pwedeng pasukin kahit walang login) ---
    public_pages = [
        'login', 'register', 'static', 'forgot_password', 
        'show_reset_page', 'verify_reset_code', 'login_google', 
        'authorize_google', 'index', 'about_us', 'faqs', 'events', 
        'events_calendar', 'logout', 'barangay_map', 'generate_qr_image',
        'uploaded_file', 'robots_txt'
    ]
    
    # --- PART B: MAINTENANCE CHECK (ISANG DB QUERY NA LANG) ---
    allowed_maintenance = ['login', 'static', 'login_google', 'authorize_google', 
                           'forgot_password', 'show_reset_page', 'verify_reset_code',
                           'admin_request_password_change',
                           'robots_txt', 'google_verify']
    
    # Check maintenance mode ONCE for all non-admin users
    if request.endpoint not in allowed_maintenance:
        if session.get('role') not in ADMIN_ROLES:
            if is_maintenance_mode():   # 👈 ISANG TAWAG LANG
                session.clear()
                flash('The system is currently under maintenance. Please try again later.', 'warning')
                return redirect(url_for('login'))
    
    # --- PART C: HARDCORE SESSION LOCK ---
    if 'user_id' in session:
        referer = request.headers.get('Referer', '')
        if request.endpoint == 'login' and request.method == 'GET':
            if referer and request.host_url in referer and '/login' not in referer:
                role = session.get('role')
                if role == 'head_admin':
                    return redirect(url_for('head_admin_dashboard'))
                elif role == 'admin_documents':
                    return redirect(url_for('sec_admin_dashboard'))
                elif role == 'admin_court_1':
                    return redirect(url_for('court1_dashboard'))
                elif role == 'admin_court_2':
                    return redirect(url_for('court2_dashboard'))
                elif role == 'admin_court_3':
                    return redirect(url_for('court3_dashboard'))
                elif role == 'admin_court_4':
                    return redirect(url_for('court4_dashboard'))
                return redirect(url_for('dashboard'))
        return
   
# ============================================================
# ✅ PASSWORD VERSION CHECK (Force logout pag pinalitan ng head admin)
# ============================================================
@app.before_request
def check_password_version():
    """Force logout kung nagbago ang password_version."""
    skip_endpoints = [
        'login', 'logout', 'static', 'login_google', 'authorize_google',
        'forgot_password', 'show_reset_page', 'verify_reset_code',
        'admin_request_password_change',
        'index', 'register', 'about_us', 'faqs', 'barangay_map',
        'generate_qr_image', 'uploaded_file', 'robots_txt', 'google_verify'
    ]
    if request.endpoint in skip_endpoints:
        return

    if 'user_id' in session and 'password_version' in session:
        try:
            conn = get_db()
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SELECT password_version FROM users WHERE id = %s",
                           (session['user_id'],))
            user = cursor.fetchone()
            conn.close()

            if user:
                current_version = user.get('password_version', 0) or 0
                session_version = session.get('password_version', 0) or 0

                if current_version != session_version:
                    session.clear()
                    session.modified = True
                    flash('Your password was changed by the Head Admin. Please login again with your new password.', 'warning')
                    return redirect(url_for('login'))
        except Exception as e:
            print(f"Password version check error: {e}")

# ============================================================
# LOGIN ROUTE
# ============================================================
@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if session.get('login_attempts', 0) >= 3:
        lockout_time = session.get('lockout_time', 0)
        current_time = time.time()
        if current_time < lockout_time:
            remaining = int(lockout_time - current_time)
            lockout_msg = f"Too many failed attempts. Please wait {remaining} seconds before trying again."
            return render_template('login.html', login_error=True, lockout_message=lockout_msg)
        else:
            session['login_attempts'] = 0
            session['lockout_time'] = 0

    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        role = request.form.get('role', 'resident')

        if not email or not password:
            flash('Please fill in all fields.', 'warning')
            return render_template('login.html')

        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
        user = cursor.fetchone()
        conn.close()

        if user:
            if not user['is_verified']:
                flash('Your account has been deactivated. Please contact the administrator.', 'danger')
                return render_template('login.html')

            if not user['password']:
                flash('This account uses Google Sign-In. Please click "Continue with Google" to log in.', 'info')
                return render_template('login.html')

            if not safe_check_password(user['password'], password):
                session['login_attempts'] = session.get('login_attempts', 0) + 1
                if session['login_attempts'] >= 3:
                    session['lockout_time'] = time.time() + 30
                    lockout_msg = "Too many failed attempts. Please wait 30 seconds before trying again."
                    return render_template('login.html', login_error=True, lockout_message=lockout_msg)
                return render_template('login.html', login_error=True)

            if role == 'admin' and user['role'] not in ADMIN_ROLES:
                flash('You are not authorized as admin.', 'danger')
                return render_template('login.html')

            if role == 'resident' and user['role'] in ADMIN_ROLES:
                flash('This is an Admin account. Please select "Admin" in the dropdown to login.', 'danger')
                return render_template('login.html')

            session.pop('login_attempts', None)
            session.pop('lockout_time', None)
            session['user_id'] = user['id']
            session['fullname'] = f"{user['first_name']} {user['last_name']}"
            session['email'] = user['email']
            session['role'] = user['role']
            session['temp_password'] = bool(user.get('temp_password', False))
            session['password_version'] = user.get('password_version', 0)   # ✅ IDAGDAG ITO

            # flash(f'Welcome back, {session["fullname"]}!', 'success')
            try:
                log_conn = get_db()
                log_cursor = log_conn.cursor()
                log_cursor.execute("""
                    INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
                    VALUES (%s, %s, %s, %s)
                """, (user['id'], 'login', None, f'{user["role"]} logged in from {request.remote_addr}'))
                log_conn.commit()
                log_conn.close()
            except Exception as e:
                print(f"Login log error: {e}")

            if user['role'] == 'head_admin':
                return redirect(url_for('head_admin_dashboard'))
            elif user['role'] == 'admin_documents':
                return redirect(url_for('sec_admin_dashboard'))
            elif user['role'] == 'admin_court_1':
                return redirect(url_for('court1_dashboard'))
            elif user['role'] == 'admin_court_2':
                return redirect(url_for('court2_dashboard'))
            elif user['role'] == 'admin_court_3':
                return redirect(url_for('court3_dashboard'))
            elif user['role'] == 'admin_court_4':
                return redirect(url_for('court4_dashboard'))
            return redirect(url_for('dashboard'))
        else:
            session['login_attempts'] = session.get('login_attempts', 0) + 1
            if session['login_attempts'] >= 3:
                session['lockout_time'] = time.time() + 30
                lockout_msg = "Too many failed attempts. Please wait 30 seconds before trying again."
                return render_template('login.html', login_error=True, lockout_message=lockout_msg)
            return render_template('login.html', login_error=True)

    return render_template('login.html')

# ============================================================
# GOOGLE LOGIN ROUTES
# ============================================================
@app.route('/login/google')
def login_google():
    state = secrets.token_urlsafe(32)
    session['oauth_state'] = state
    redirect_uri = url_for('authorize_google', _external=True)
    return google.authorize_redirect(
        redirect_uri,
        state=state,
        prompt='select_account'
    )

@app.route('/login/google/authorized')
def authorize_google():
    try:
        # ✅ I-VALIDATE ANG STATE PARAMETER (CSRF protection)
        state = request.args.get('state')
        if not state or state != session.get('oauth_state'):
            flash('Invalid OAuth state. Please try again.', 'danger')
            return redirect(url_for('login'))
        session.pop('oauth_state', None)

        # Ito na yung original mong code
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
        if not user_info:
            flash('Hindi makuha ang Google user info. Please try again.', 'danger')
            return redirect(url_for('login'))
        if not user_info.get('email_verified'):
            flash('Your Google email is not verified.', 'danger')
            return redirect(url_for('login'))
        google_id = user_info['sub']
        email = user_info['email']
        name = user_info.get('name', email.split('@')[0])
        name_parts = name.split(' ', 1)
        first_name = name_parts[0]
        last_name = name_parts[1] if len(name_parts) > 1 else ''

        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
        user = cursor.fetchone()
        if user:
            if not user.get('google_id'):
                cursor.execute("UPDATE users SET google_id = %s WHERE id = %s", (google_id, user['id']))
                conn.commit()
            if not user['is_verified']:
                conn.close()
                flash('Your account has been deactivated. Please contact the administrator.', 'danger')
                return redirect(url_for('login'))
        else:
            cursor.execute("""
                INSERT INTO users (first_name, last_name, email, password, google_id, role, is_verified)
                VALUES (%s, %s, %s, NULL, %s, 'resident', TRUE)
            """, (first_name, last_name, email, google_id))
            conn.commit()
            cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
            user = cursor.fetchone()
        conn.close()

        session['user_id'] = user['id']
        session['fullname'] = f"{user['first_name']} {user['last_name']}"
        session['email'] = user['email']
        session['role'] = user['role']
        session['temp_password'] = bool(user.get('temp_password', False))
        session['password_version'] = user.get('password_version', 0)  
         # flash(f'Welcome back, {session["fullname"]}!', 'success')

        if user['role'] == 'resident':
            return redirect(url_for('dashboard'))
        role = user['role']
        if role == 'head_admin':
            return redirect(url_for('head_admin_dashboard'))
        elif role == 'admin_documents':
            return redirect(url_for('sec_admin_dashboard'))
        elif role == 'admin_court_1':
            return redirect(url_for('court1_dashboard'))
        elif role == 'admin_court_2':
            return redirect(url_for('court2_dashboard'))
        elif role == 'admin_court_3':
            return redirect(url_for('court3_dashboard'))
        elif role == 'admin_court_4':
            return redirect(url_for('court4_dashboard'))
        return redirect(url_for('dashboard'))

    except Exception as e:
        print(f"Google login error: {e}")
        import traceback
        traceback.print_exc()
        flash('Google login failed. Please try again.', 'danger')
        return redirect(url_for('login'))
    
# ============================================================
# REGISTER ROUTE
# ============================================================
@app.route('/register', methods=['GET', 'POST'])
@limiter.limit("5 per hour", methods=["POST"])
def register():
    if request.method == 'POST':
        first_name = request.form.get('first_name', '').strip()
        last_name = request.form.get('last_name', '').strip()
        email = request.form.get('email', '').strip()
        contact_number = request.form.get('contact_number', '').strip()
        address = request.form.get('address', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        if not first_name or not last_name or not email or not password:
            flash('Please fill in all required fields.', 'danger')
            return render_template('register.html')

        if password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return render_template('register.html')

        if len(password) < 8:
            flash('Password must be at least 8 characters long.', 'danger')
            return render_template('register.html')

        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
        existing = cursor.fetchone()
        if existing:
            conn.close()
            flash('Email address already registered. Please login.', 'danger')
            return render_template('register.html')

        hashed_password = generate_password_hash(password)
        cursor.execute("""
            INSERT INTO users (first_name, last_name, email, password, contact_number, address, role, is_verified)
            VALUES (%s, %s, %s, %s, %s, %s, 'resident', TRUE)
        """, (first_name, last_name, email, hashed_password, contact_number, address))
        conn.commit()
        conn.close()

        subject = "Welcome to Barangay Sto. Nino Online Services!"
        body_html = f"""
        <!DOCTYPE html>
        <html><body style="margin:0;padding:0;background:#eef2f7;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#eef2f7;padding:40px 15px;">
        <tr><td align="center">
        <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
            <tr><td style="background:linear-gradient(135deg,#0f3d2a 0%,#145233 60%,#3b7dd8 100%);padding:45px 30px 35px;text-align:center;">
                <div style="width:80px;height:80px;background:#fff;border-radius:50%;margin:0 auto 18px;line-height:80px;font-size:38px;">🏛️</div>
                <h1 style="margin:0;color:#fff;font-size:24px;">Barangay Sto. Nino</h1>
                <p style="margin:8px 0 0;color:#c9d6f0;font-size:12px;letter-spacing:2px;text-transform:uppercase;">Online Services Portal</p>
            </td></tr>
            <tr><td style="padding:40px;">
                <h2 style="margin:0 0 12px;color:#0f3d2a;font-size:26px;text-align:center;">Welcome, {esc(first_name)}!</h2>
                <p style="margin:0 0 30px;color:#64748b;font-size:15px;line-height:1.7;text-align:center;">Your account has been successfully created.</p>
                <p style="margin:0 0 15px;color:#0f3d2a;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;">Account Details</p>
                <table width="100%" style="background:#f8fafc;border-radius:12px;padding:20px;border:1px solid #e2e8f0;">
                    <tr><td style="padding:8px 0;color:#94a3b8;font-size:13px;width:130px;">Email</td><td style="padding:8px 0;color:#1e293b;font-size:14px;font-weight:600;">{esc(email)}</td></tr>
                    <tr><td style="padding:8px 0;color:#94a3b8;font-size:13px;">Account Type</td><td style="padding:8px 0;color:#1e293b;font-size:14px;font-weight:600;">Resident</td></tr>
                    <tr><td style="padding:8px 0;color:#94a3b8;font-size:13px;">Date Registered</td><td style="padding:8px 0;color:#1e293b;font-size:14px;font-weight:600;">{datetime.datetime.now().strftime('%B %d, %Y')}</td></tr>
                </table>
                <table width="100%" style="margin:30px 0 10px;"><tr><td align="center">
                    <a href="{BASE_URL}/login" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a 0%,#2a5298 100%);color:#fff;padding:16px 50px;text-decoration:none;border-radius:10px;font-weight:700;font-size:15px;">Login to Your Account</a>
                </td></tr></table>
            </td></tr>
            <tr><td style="background:linear-gradient(135deg,#0f3d2a 0%,#2a5298 100%);padding:30px 40px;text-align:center;">
                <p style="margin:0 0 8px;color:#fff;font-size:14px;font-weight:700;">Barangay Sto. Nino</p>
                <p style="margin:0;color:#c9d6f0;font-size:12px;">Parañaque City, Metro Manila</p>
            </td></tr>
        </table>
        </td></tr></table>
        </body></html>
        """
        send_email(email, subject, body_html)

        flash('Registration successful! Please check your email. You can now login.', 'success')
        return redirect(url_for('login'))

    return render_template('register.html')

# ============================================================
# RESIDENT ROUTES
# ============================================================
@app.route('/dashboard')
@role_required('resident')
def dashboard():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()

    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE user_id = %s", (session['user_id'],))
    total_docs = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) as pending FROM document_requests WHERE user_id = %s AND status = 'pending'", (session['user_id'],))
    pending_docs = cursor.fetchone()['pending']

    cursor.execute("SELECT COUNT(*) as processing FROM document_requests WHERE user_id = %s AND status = 'processing'", (session['user_id'],))
    processing_docs = cursor.fetchone()['processing']

    cursor.execute("SELECT COUNT(*) as ready FROM document_requests WHERE user_id = %s AND status = 'ready_for_pickup'", (session['user_id'],))
    ready_docs = cursor.fetchone()['ready']

    cursor.execute("SELECT COUNT(*) as rejected FROM document_requests WHERE user_id = %s AND status = 'rejected'", (session['user_id'],))
    rejected_docs = cursor.fetchone()['rejected']

    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE user_id = %s", (session['user_id'],))
    total_events = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) as pending FROM event_permits WHERE user_id = %s AND status = 'pending'", (session['user_id'],))
    pending_events = cursor.fetchone()['pending']

    cursor.execute("SELECT COUNT(*) as approved FROM event_permits WHERE user_id = %s AND status = 'approved'", (session['user_id'],))
    approved_events = cursor.fetchone()['approved']

    cursor.execute("SELECT COUNT(*) as rejected FROM event_permits WHERE user_id = %s AND status = 'rejected'", (session['user_id'],))
    rejected_events = cursor.fetchone()['rejected']

    cursor.execute("""
        SELECT * FROM announcements
        WHERE is_draft = FALSE
        ORDER BY is_pinned DESC, created_at DESC
        LIMIT 5
    """)
    announcements = cursor.fetchall()

    cursor.execute("SELECT * FROM document_requests WHERE user_id = %s ORDER BY created_at DESC LIMIT 5", (session['user_id'],))
    recent_docs = cursor.fetchall()

    cursor.execute("""
        SELECT id, event_name, event_date, start_time, end_time, venue,
               status, reference_number, queuing_number, requested_at
        FROM event_permits
        WHERE user_id = %s
        ORDER BY requested_at DESC
        LIMIT 5
    """, (session['user_id'],))
    recent_events = cursor.fetchall()
    conn.close()

    return render_template('dashboard.html',
                         user=user,
                         total_docs=total_docs,
                         pending_docs=pending_docs,
                         processing_docs=processing_docs,
                         ready_docs=ready_docs,
                         rejected_docs=rejected_docs,
                         total_events=total_events,
                         pending_events=pending_events,
                         approved_events=approved_events,
                         rejected_events=rejected_events,
                         announcements=announcements,
                         recent_docs=recent_docs,
                         recent_events=recent_events)

@app.route('/faqs')
def faqs():
    return render_template('faqs.html')

@app.route('/profile')
@role_required('resident')
def profile():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    conn.close()
    return render_template('profile.html', user=user)



@app.route('/user-update-profile', methods=['POST'])
@role_required('resident')
def user_update_profile():
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()
    email = request.form.get('email', '').strip()
    contact_number = request.form.get('contact_number', '').strip()
    address = request.form.get('address', '').strip()

    if not first_name or not last_name or not email:
        flash('Please fill in all required fields.', 'danger')
        return redirect(url_for('user_settings'))

    # Email change: kailangang naka-verify ng OTP (chine-check sa server, hindi lang sa browser)
    current_email = (session.get('email') or '').strip().lower()
    if email.lower() != current_email:
        verified_email = (session.get('profile_otp_verified_email') or '').lower()
        verified_at = session.get('profile_otp_verified_at', 0)
        if (verified_email != email.lower()
                or datetime.datetime.now().timestamp() - verified_at > PROFILE_OTP_TTL):
            flash('Please verify your new email with the code we sent before saving.', 'danger')
            return redirect(url_for('user_settings'))

        dup_conn = get_db()
        dup_cursor = dup_conn.cursor()
        dup_cursor.execute("SELECT id FROM users WHERE email = %s AND id != %s", (email, session['user_id']))
        email_taken = dup_cursor.fetchone()
        dup_conn.close()
        if email_taken:
            flash('That email is already used by another account.', 'danger')
            return redirect(url_for('user_settings'))

        session.pop('profile_otp_verified_email', None)
        session.pop('profile_otp_verified_at', None)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE users SET
            first_name = %s,
            last_name = %s,
            email = %s,
            contact_number = %s,
            address = %s
        WHERE id = %s
    """, (first_name, last_name, email, contact_number, address, session['user_id']))
    conn.commit()
    conn.close()

    session['fullname'] = f"{first_name} {last_name}"
    session['email'] = email

    # ============================================================
    # ✅ SAVE SA ACTIVITY LOGS
    # ============================================================
    try:
        log_conn = get_db()
        log_cursor = log_conn.cursor()
        log_cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (session['user_id'], 'profile_updated', None,
              f'Resident updated profile: {first_name} {last_name} ({email}) from {request.remote_addr}'))
        log_conn.commit()
        log_conn.close()
    except Exception as e:
        print(f"Activity log error: {e}")

    # ============================================================
    # ✅ SEND EMAIL CONFIRMATION
    # ============================================================
    subject = "Profile Update Confirmation - Barangay Sto. Nino"
    body_html = f"""
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
            <tr><td align="center">
                <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                            <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">✅</div>
                            <h1 style="margin:0;color:#fff;font-size:22px;">Profile Updated Successfully</h1>
                        </td>
                    </tr>
                    <tr>
                        <td style="padding:35px 40px;">
                            <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">Hello, {esc(first_name)}!</h2>
                            <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">
                                Your profile details have been successfully updated on <strong>{datetime.datetime.now().strftime('%B %d, %Y at %I:%M %p')}</strong>. Here are your current information:
                            </p>
                            <table style="background:#f4f8f5;padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                                <tr><td style="padding:6px 0;"><strong>Full Name:</strong> {esc(first_name)} {esc(last_name)}</td></tr>
                                <tr><td style="padding:6px 0;"><strong>Email:</strong> {esc(email)}</td></tr>
                                <tr><td style="padding:6px 0;"><strong>Contact No:</strong> {esc(contact_number if contact_number else 'N/A')}</td></tr>
                                <tr><td style="padding:6px 0;"><strong>Address:</strong> {esc(address if address else 'N/A')}</td></tr>
                            </table>
                            <table style="background:#fef2f2;border-left:4px solid #ef4444;padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                                <tr><td style="color:#991b1b;font-size:13px;">
                                    ⚠️ <strong>If you did not make this change,</strong> please contact the Barangay Office immediately.
                                </td></tr>
                            </table>
                        </td>
                    </tr>
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:20px;text-align:center;">
                            <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                        </td>
                    </tr>
                </table>
            </td></tr>
        </table>
    </body>
    </html>
    """
    send_email(email, subject, body_html)

    flash('Profile updated successfully! A confirmation email has been sent.', 'success')
    return redirect(url_for('user_settings'))


@app.route('/user-change-password', methods=['POST'])
@role_required('resident')
def user_change_password():
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    if not current_password or not new_password or not confirm_password:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('user_settings'))

    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('user_settings'))

    if len(new_password) < 8:
        flash('New password must be at least 8 characters.', 'danger')
        return redirect(url_for('user_settings'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT password, email, first_name FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()

    otp_verified = session.get('password_otp_verified', False)
    otp_verified_at = session.get('password_otp_verified_at', 0)
    otp_valid = otp_verified and (datetime.datetime.now().timestamp() - otp_verified_at) < 300

    if not otp_valid:
        if not user or not safe_check_password(user['password'], current_password):
            conn.close()
            flash('Current password is incorrect or OTP expired. Please try again.', 'danger')
            return redirect(url_for('user_settings'))
    else:
        if not user:
            conn.close()
            flash('User not found.', 'danger')
            return redirect(url_for('user_settings'))

    session.pop('password_otp_verified', None)
    session.pop('password_otp_verified_at', None)

    hashed_password = generate_password_hash(new_password)
    cursor.execute("UPDATE users SET password = %s WHERE id = %s", (hashed_password, session['user_id']))
    conn.commit()
    conn.close()

    # ============================================================
    # ✅ SEND EMAIL CONFIRMATION
    # ============================================================
    subject = "Password Changed Successfully - Barangay Sto. Nino"
    body_html = f"""
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
            <tr><td align="center">
                <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#2a5298);padding:35px;text-align:center;">
                            <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">🔒</div>
                            <h1 style="margin:0;color:#fff;font-size:22px;">Password Changed</h1>
                        </td>
                    </tr>
                    <tr>
                        <td style="padding:35px 40px;">
                            <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">Hello, {esc(user['first_name'])}!</h2>
                            <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">
                                Your password has been successfully changed on <strong>{datetime.datetime.now().strftime('%B %d, %Y at %I:%M %p')}</strong>.
                            </p>
                            <table style="background:#fef2f2;border-left:4px solid #ef4444;padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                                <tr><td style="color:#991b1b;font-size:13px;">
                                    ⚠️ <strong>If you did not make this change,</strong> please contact the Barangay Office immediately.
                                </td></tr>
                            </table>
                        </td>
                    </tr>
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#2a5298);padding:20px;text-align:center;">
                            <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                        </td>
                    </tr>
                </table>
            </td></tr>
        </table>
    </body>
    </html>
    """
    send_email(user['email'], subject, body_html)

    # ============================================================
    # ✅ SAVE SA ACTIVITY LOGS
    # ============================================================
    try:
        log_conn = get_db()
        log_cursor = log_conn.cursor()
        log_cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (session['user_id'], 'password_changed', None,
              f'Resident changed their password from {request.remote_addr}'))
        log_conn.commit()
        log_conn.close()
    except Exception as e:
        print(f"Activity log error: {e}")

    flash('Password changed successfully! A confirmation email has been sent.', 'success')
    return redirect(url_for('user_settings'))


# ============================================================
# EVENTS CALENDAR (RESIDENT)
# ============================================================
@app.route('/events-calendar')
def events_calendar():
    if 'user_id' not in session:
        flash('Please login first.', 'warning')
        return redirect(url_for('login'))
    return render_template('events_calendar.html')

@app.route('/events')
def events():
    return redirect(url_for('events_calendar'))

@app.route('/barangay-map')
def barangay_map():
    return render_template('barangay_map.html')

# ============================================================
# EVENT CRUD API
# ============================================================
    
@app.route('/api/events/<int:event_id>', methods=['GET'])
def api_get_event(event_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Please login first.'}), 401

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.id = %s
    """, (event_id,))
    event = cursor.fetchone()
    conn.close()

    if not event:
        return jsonify({'error': 'Event not found'}), 404

    # ============================================================
    # ✅ SECURITY: VENUE / OWNERSHIP RESTRICTION
    # ============================================================
    user_role = session.get('role')
    user_id = session.get('user_id')

    if user_role in COURT_CONFIG:
        # Court admin: pwede lang makita ang events sa kanyang venue
        expected_venue = COURT_CONFIG[user_role]['venue']
        if event['venue'] != expected_venue:
            return jsonify({'error': 'Unauthorized. This event belongs to another court.'}), 403

    elif user_role == 'resident':
        # Resident: pwede lang makita ang SARILING event
        if event['user_id'] != user_id:
            return jsonify({'error': 'Unauthorized. You can only view your own events.'}), 403

    elif user_role == 'admin_documents':
        # Documents admin: walang access sa event permits
        return jsonify({'error': 'Unauthorized. Documents admin cannot view event details.'}), 403

    # head_admin: full access (walang restriction)

    # ============================================================
    # FORMAT DATES/TIMES
    # ============================================================
    if event.get('event_date') and hasattr(event['event_date'], 'strftime'):
        event['event_date'] = event['event_date'].strftime('%Y-%m-%d')
    if event.get('requested_at') and hasattr(event['requested_at'], 'strftime'):
        event['requested_at'] = event['requested_at'].strftime('%Y-%m-%d %H:%M:%S')
    if event.get('start_time'):
        event['start_time'] = str(event['start_time'])
    if event.get('end_time'):
        event['end_time'] = str(event['end_time'])
    return jsonify({'success': True, 'event': event})

@app.route('/api/events/<int:event_id>', methods=['PUT'])
def api_update_event(event_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Please login first.'}), 401

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM event_permits WHERE id = %s AND user_id = %s", (event_id, session['user_id']))
    event = cursor.fetchone()

    if not event:
        conn.close()
        return jsonify({'error': 'Event not found or you do not have permission'}), 404

    if event['status'] != 'pending':
        conn.close()
        return jsonify({'error': 'Only pending events can be edited'}), 400

    data = request.get_json()
    event_name = data.get('event_name', event['event_name']).strip()
    event_description = (data.get('event_description', event['event_description']) or '').strip()
    purpose = (data.get('purpose', event.get('purpose', '')) or '').strip()
    contact_person = (data.get('contact_person', event.get('contact_person', '')) or '').strip()
    contact_phone = (data.get('contact_phone', event.get('contact_phone', '')) or '').strip()
    event_date = data.get('event_date', str(event['event_date'])).strip()
    start_time = data.get('start_time', str(event['start_time'])).strip()[:5]
    end_time = data.get('end_time', str(event['end_time'])).strip()[:5]
    estimated_attendees = data.get('estimated_attendees', event['estimated_attendees'])
    venue = data.get('venue', event['venue']).strip()

    if not event_name or not event_date or not start_time or not end_time or not venue:
        conn.close()
        return jsonify({'error': 'Please fill in all required fields.'}), 400
    if not purpose:
        conn.close()
        return jsonify({'error': 'Purpose is required.'}), 400
    if not contact_person:
        conn.close()
        return jsonify({'error': 'Contact person is required.'}), 400
    if not contact_phone:
        conn.close()
        return jsonify({'error': 'Contact phone is required.'}), 400
    if start_time >= end_time:
        conn.close()
        return jsonify({'error': 'End time must be after start time.'}), 400

    cursor.execute("""
        UPDATE event_permits SET
            event_name = %s,
            event_description = %s,
            purpose = %s,
            contact_person = %s,
            contact_phone = %s,
            event_date = %s,
            start_time = %s,
            end_time = %s,
            estimated_attendees = %s,
            venue = %s
        WHERE id = %s
    """, (event_name, event_description, purpose, contact_person, contact_phone,
          event_date, start_time, end_time, estimated_attendees, venue, event_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Event updated successfully'})

@app.route('/api/events/<int:event_id>', methods=['DELETE'])
def api_delete_event(event_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Please login first.'}), 401

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM event_permits WHERE id = %s AND user_id = %s", (event_id, session['user_id']))
    event = cursor.fetchone()

    if not event:
        conn.close()
        return jsonify({'error': 'Event not found or you do not have permission'}), 404
    if event['status'] != 'pending':
        conn.close()
        return jsonify({'error': 'Only pending events can be deleted'}), 400

    cursor.execute("DELETE FROM event_permits WHERE id = %s", (event_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Event deleted successfully'})


@app.route('/my-requests')
@role_required('resident')
def my_requests():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    # DOCUMENTS: Hindi na isasama ang cancelled para mawala pagka-refresh
    cursor.execute("SELECT * FROM document_requests WHERE user_id = %s AND status != 'cancelled' ORDER BY created_at DESC", (session['user_id'],))
    document_requests = cursor.fetchall()

    # PERMITS: Hindi na isasama ang cancelled para mawala pagka-refresh
    cursor.execute("SELECT * FROM event_permits WHERE user_id = %s AND status != 'cancelled' ORDER BY requested_at DESC", (session['user_id'],))
    event_permits = cursor.fetchall()

    # DOCUMENTS COUNTS
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE user_id = %s", (session['user_id'],))
    total_docs = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as pending FROM document_requests WHERE user_id = %s AND status = 'pending'", (session['user_id'],))
    pending_docs = cursor.fetchone()['pending']
    cursor.execute("SELECT COUNT(*) as processing FROM document_requests WHERE user_id = %s AND status = 'processing'", (session['user_id'],))
    processing_docs = cursor.fetchone()['processing']
    cursor.execute("SELECT COUNT(*) as ready FROM document_requests WHERE user_id = %s AND status = 'ready_for_pickup'", (session['user_id'],))
    ready_docs = cursor.fetchone()['ready']
    cursor.execute("SELECT COUNT(*) as rejected FROM document_requests WHERE user_id = %s AND status = 'rejected'", (session['user_id'],))
    rejected_docs = cursor.fetchone()['rejected']
    cursor.execute("SELECT COUNT(*) as cancelled FROM document_requests WHERE user_id = %s AND status = 'cancelled'", (session['user_id'],))
    cancelled_docs = cursor.fetchone()['cancelled']

    # PERMITS COUNTS
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE user_id = %s", (session['user_id'],))
    total_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as pending FROM event_permits WHERE user_id = %s AND status = 'pending'", (session['user_id'],))
    pending_events = cursor.fetchone()['pending']
    cursor.execute("SELECT COUNT(*) as approved FROM event_permits WHERE user_id = %s AND status = 'approved'", (session['user_id'],))
    approved_events = cursor.fetchone()['approved']
    cursor.execute("SELECT COUNT(*) as rejected FROM event_permits WHERE user_id = %s AND status = 'rejected'", (session['user_id'],))
    rejected_events = cursor.fetchone()['rejected']
    cursor.execute("SELECT COUNT(*) as cancelled FROM event_permits WHERE user_id = %s AND status = 'cancelled'", (session['user_id'],))
    cancelled_events = cursor.fetchone()['cancelled']
    
    conn.close()

    return render_template('my_requests.html',
                         document_requests=document_requests,
                         event_permits=event_permits,
                         total_docs=total_docs,
                         pending_docs=pending_docs,
                         processing_docs=processing_docs,
                         ready_docs=ready_docs,
                         rejected_docs=rejected_docs,
                         cancelled_docs=cancelled_docs,
                         total_events=total_events,
                         pending_events=pending_events,
                         approved_events=approved_events,
                         rejected_events=rejected_events,
                         cancelled_events=cancelled_events)
# ============================================================
# CANCEL ROUTES (Pending Only)
# ============================================================
@app.route('/cancel-document/<int:doc_id>', methods=['POST'])
@role_required('resident')
def cancel_document(doc_id):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT id, status, reference_number, document_type FROM document_requests WHERE id = %s AND user_id = %s", (doc_id, session['user_id']))
        doc = cursor.fetchone()
        if not doc:
            return jsonify({'success': False, 'error': 'Request not found.'}), 404
        if doc['status'] != 'pending':
            return jsonify({'success': False, 'error': 'Only PENDING requests can be cancelled.'}), 400

        cursor.execute("UPDATE document_requests SET status = 'cancelled' WHERE id = %s", (doc_id,))
        conn.commit()

        notify_role(['admin_documents', 'head_admin'], '❌ Document Request Cancelled',
            f'{session["fullname"]} cancelled their {doc["document_type"].replace("_", " ").title()} request. Ref: {doc["reference_number"]}',
            'document_cancelled', link='/admin/documents')

        return jsonify({'success': True, 'message': 'Request cancelled successfully.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@app.route('/cancel-permit/<int:permit_id>', methods=['POST'])
@role_required('resident')
def cancel_permit(permit_id):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT id, status, reference_number, event_name, venue FROM event_permits WHERE id = %s AND user_id = %s", (permit_id, session['user_id']))
        permit = cursor.fetchone()
        if not permit:
            return jsonify({'success': False, 'error': 'Permit not found.'}), 404
        if permit['status'] != 'pending':
            return jsonify({'success': False, 'error': 'Only PENDING permits can be cancelled.'}), 400

        cursor.execute("UPDATE event_permits SET status = 'cancelled' WHERE id = %s", (permit_id,))
        conn.commit()

        court_role = get_court_role_by_venue(permit['venue'])
        admin_roles = ['head_admin']
        if court_role: admin_roles.append(court_role)

        notify_role(admin_roles, '❌ Permit Cancelled',
            f'{session["fullname"]} cancelled their permit for "{permit["event_name"]}". Ref: {permit["reference_number"]}',
            'permit_cancelled', link='/admin/events')

        return jsonify({'success': True, 'message': 'Permit cancelled successfully.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/my_request')
@role_required('resident')
def my_request():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM document_requests WHERE user_id = %s ORDER BY created_at DESC", (session['user_id'],))
    document_requests = cursor.fetchall()
    cursor.execute("SELECT * FROM event_permits WHERE user_id = %s ORDER BY requested_at DESC", (session['user_id'],))
    event_permits = cursor.fetchall()
    conn.close()
    return render_template('my_request.html',
                         document_requests=document_requests,
                         event_permits=event_permits)

@app.route('/about_us')
def about_us():
    return render_template('about_us.html')

@app.route('/request-document', methods=['GET'])
@role_required('resident')
def request_document():
    return render_template('request_document.html')

@app.route('/request-document', methods=['POST'])
@role_required('resident')
def request_document_post():
    document_type = request.form.get('document_type', '').strip()
    surname = request.form.get('surname', '').strip()
    given_name = request.form.get('given_name', '').strip()
    middle_name = request.form.get('middle_name', '').strip()
    address = request.form.get('address', '').strip()
    contact_no = request.form.get('contact_no', '').strip()
    civil_status = request.form.get('civil_status', '').strip()
    age = request.form.get('age', '').strip()
    age = int(age) if age.isdigit() else 0
    dob = blank_to_none(request.form.get('dob'))
    precinct_no = request.form.get('precinct_no', '').strip()
    place_of_birth = request.form.get('place_of_birth', '').strip()
    length_of_stay = request.form.get('length_of_stay', '').strip()
    residency_type = request.form.get('residency_type', '').strip()
    lessor_name = request.form.get('lessor_name', '').strip()
    lessor_address = request.form.get('lessor_address', '').strip()
    rep_position = request.form.get('rep_position', '').strip()
    father_name = request.form.get('father_name', '').strip()
    mother_name = request.form.get('mother_name', '').strip()
    spouse_name = request.form.get('spouse_name', '').strip()
    occupation = request.form.get('occupation', '').strip()
    emergency_name = request.form.get('emergency_name', '').strip()
    emergency_number = request.form.get('emergency_number', '').strip()
    ref1_name = request.form.get('ref1_name', '').strip()
    ref1_contact = request.form.get('ref1_contact', '').strip()
    ref1_address = request.form.get('ref1_address', '').strip()
    ref2_name = request.form.get('ref2_name', '').strip()
    ref2_contact = request.form.get('ref2_contact', '').strip()
    ref2_address = request.form.get('ref2_address', '').strip()
    purpose = request.form.get('purpose', '').strip()
    printed_name = request.form.get('printed_name', '').strip()
    signature_date = blank_to_none(request.form.get('signature_date'))

    if not document_type or not surname or not given_name or not address:
        flash('Please fill in all required fields.', 'danger')
        return redirect(url_for('request_document'))

    file_data = None
    if 'fileInput' in request.files:
        file_data = save_uploaded_file(request.files['fileInput'])

    ref_num = f"DOC-{datetime.datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"
    queue_num = get_next_queue_number('document_requests')

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO document_requests (
                user_id, document_type, surname, given_name, middle_name,
                address, contact_no, civil_status, age, dob,
                precinct_no, place_of_birth, length_of_stay, residency_type,
                lessor_name, lessor_address, rep_position,
                father_name, mother_name, spouse_name, occupation,
                emergency_name, emergency_number,
                ref1_name, ref1_address, ref2_name, ref2_address,
                purpose, printed_name, signature_date,
                reference_number, queuing_number, status,
                document_path
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, 'pending',
                %s
            )
        """, (
            session['user_id'], document_type, surname, given_name, middle_name,
            address, contact_no, civil_status, age, dob,
            precinct_no, place_of_birth, length_of_stay, residency_type,
            lessor_name, lessor_address, rep_position,
            father_name, mother_name, spouse_name, occupation,
            emergency_name, emergency_number,
            ref1_name, ref1_address, ref2_name, ref2_address,
            purpose, printed_name, signature_date,
            ref_num, queue_num, file_data
        ))
        conn.commit()

        create_notification(
            session['user_id'],
            '📄 Document Request Submitted',
            f'Your {document_type.replace("_", " ").title()} request is now pending. Reference: {ref_num} | Queue: {queue_num}',
            'document_submitted',
            link='/my-requests'
        )

        admin_users = notify_role(
            ['admin_documents', 'head_admin'],
            '🔔 New Document Request',
            f'{session["fullname"]} requested {document_type.replace("_", " ").title()}. Reference: {ref_num}',
            'document_new_request',
            link='/admin/documents'
        )

        cursor2 = conn.cursor(dictionary=True)
        cursor2.execute("SELECT first_name, email FROM users WHERE id = %s", (session['user_id'],))
        resident_info = cursor2.fetchone()

        if resident_info:
            subject = f"Document Request Received - {ref_num}"
            body_html = f"""
            <html><body style="font-family:Arial,sans-serif;padding:20px;">
                <h2 style="color:#0f3d2a;">📄 Document Request Received</h2>
                <p>Hello <strong>{esc(resident_info['first_name'])}</strong>,</p>
                <p>Natanggap na namin ang iyong request para sa <strong>{esc(document_type.replace('_', ' ').title())}</strong>.</p>
                <table style="background:#f4f8f5;padding:15px;border-radius:10px;margin:20px 0;">
                    <tr><td><strong>Reference No:</strong> {ref_num}</td></tr>
                    <tr><td><strong>Queue No:</strong> {queue_num}</td></tr>
                    <tr><td><strong>Status:</strong> <span style="color:#d97706;">PENDING</span></td></tr>
                </table>
               <a href="{BASE_URL}/login" style="display:inline-block;background:#0f3d2a;color:#fff;padding:12px 30px;text-decoration:none;border-radius:8px;margin-top:15px;">Login to Track</a>
            </body></html>
            """
            send_email(resident_info['email'], subject, body_html)

        for admin in admin_users:
            send_admin_notification_email(
                admin['email'],
                f'New Document Request - {ref_num}',
                f'New {document_type.replace("_", " ").title()} Request',
                f'A resident has submitted a new document request.',
                reference_no=ref_num,
                applicant_name=session['fullname'],
                action_type='new'
            )

        flash('Document request submitted successfully! Reference: ' + ref_num, 'success')
        return redirect(url_for('my_requests'))
    except mysql.connector.Error as e:
        flash(f'Database error: {str(e)}', 'danger')
        return redirect(url_for('request_document'))
    finally:
        conn.close()

@app.route('/submit-document-request', methods=['POST'])
@role_required('resident')
def submit_document_request():
    conn = None
    try:
        data = request.form.to_dict()
        file_data = None
        if 'fileInput' in request.files:
            uploaded = request.files['fileInput']
            if uploaded and uploaded.filename:
                file_data = save_uploaded_file(uploaded)

                               
                                # ✅ VALID ID UPLOAD — STEP 5 SERVER-SIDE VALIDATION
        valid_id_data = None
        uploaded_id = request.files.get('valid_id')
        
        if not uploaded_id or not uploaded_id.filename:
            return jsonify({'error': 'Valid ID is required. Please upload a clear photo of your ID.'}), 400
        
        # Validate file extension
        allowed_id_ext = {'jpg', 'jpeg', 'png', 'pdf'}
        id_filename = uploaded_id.filename.lower()
        if '.' not in id_filename or id_filename.rsplit('.', 1)[1] not in allowed_id_ext:
            return jsonify({'error': 'Invalid Valid ID file type. Allowed: JPG, PNG, PDF'}), 400
        
        # Validate file size (5MB)
        uploaded_id.seek(0, os.SEEK_END)
        id_size = uploaded_id.tell()
        uploaded_id.seek(0)
        if id_size > 5 * 1024 * 1024:
            return jsonify({'error': 'Valid ID file is too large. Maximum size is 5MB.'}), 400
        
        valid_id_data = save_uploaded_file(uploaded_id)
        if not valid_id_data:
            return jsonify({'error': 'Failed to save Valid ID. Please try again.'}), 400

        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("DESCRIBE document_requests")
        col_names = [col['Field'] for col in cursor.fetchall()]
        required_columns = ['user_id', 'document_type', 'reference_number', 'status']
        missing_columns = [col for col in required_columns if col not in col_names]
        if missing_columns:
            conn.close()
            return jsonify({'error': f"MISSING COLUMNS SA DATABASE: {', '.join(missing_columns)}. Idagdag mo muna ito sa MySQL!"}), 500

        doc_type = data.get('document_type', 'clearance')
        ref_num = f"DOC-{datetime.datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"
        queue_num = get_next_queue_number('document_requests')
        qr_token = generate_qr_token()

        insert_cols = ['user_id', 'document_type', 'reference_number', 'status', 'qr_token']
        insert_vals = [session['user_id'], doc_type, ref_num, 'pending', qr_token]

        if 'queuing_number' in col_names:
            insert_cols.append('queuing_number')
            insert_vals.append(queue_num)
        if file_data and 'document_path' in col_names:
            insert_cols.append('document_path')
            insert_vals.append(file_data)

                    # ✅ SAVE VALID ID PATH
        if valid_id_data and 'valid_id_path' in col_names:
            insert_cols.append('valid_id_path')
            insert_vals.append(valid_id_data)
        elif valid_id_data:
            # Fallback kung wala pang column sa DB — i-save sa document_path o gumawa ng bagong column
            print("WARNING: 'valid_id_path' column not found in document_requests table!")

        ALLOWED_COLS = {
            'surname', 'given_name', 'middle_name', 'address', 'contact_no',
            'civil_status', 'age', 'dob', 'precinct_no', 'place_of_birth',
            'length_of_stay', 'residency_type', 'lessor_name', 'lessor_address',
            'rep_position', 'father_name', 'mother_name', 'spouse_name',
            'occupation', 'emergency_name', 'emergency_number',
            'ref1_name', 'ref1_contact', 'ref1_address', 'ref2_name', 'ref2_contact', 'ref2_address',
            'purpose', 'printed_name', 'signature_date'
        }

        for key, value in data.items():
            if key in ALLOWED_COLS and key in col_names and key not in insert_cols:
                if key in NULLABLE_COLS:
                    value = blank_to_none(value)
                elif key == 'age':
                    value = int(value) if str(value).strip().isdigit() else 0
                insert_cols.append(key)
                insert_vals.append(value)

        placeholders = ', '.join(['%s'] * len(insert_cols))
        columns_str = ', '.join(insert_cols)
        sql = f"INSERT INTO document_requests ({columns_str}) VALUES ({placeholders})"
        cursor.execute(sql, tuple(insert_vals))
        conn.commit()

        cursor.execute("SELECT first_name, email FROM users WHERE id = %s", (session['user_id'],))
        resident_info = cursor.fetchone()

        if resident_info:
            create_notification(
                session['user_id'],
                '📄 Document Request Submitted',
                f'Your {doc_type.replace("_", " ").title()} request is now pending. Reference: {ref_num} | Queue: {queue_num}',
                'document_submitted',
                link='/my-requests'
            )

            subject = f"Document Request Received - {ref_num}"
            body_html = f"""
            <html><body style="font-family:Arial,sans-serif;padding:20px;">
                <h2 style="color:#0f3d2a;">📄 Document Request Received</h2>
                <p>Hello <strong>{esc(resident_info['first_name'])}</strong>,</p>
                <p>Natanggap na namin ang iyong request para sa <strong>{esc(doc_type.replace('_', ' ').title())}</strong>.</p>
                <table style="background:#f4f8f5;padding:15px;border-radius:10px;margin:20px 0;">
                    <tr><td><strong>Reference No:</strong> {ref_num}</td></tr>
                    <tr><td><strong>Queue No:</strong> {queue_num}</td></tr>
                    <tr><td><strong>Status:</strong> <span style="color:#d97706;">PENDING</span></td></tr>
                </table>
            </body></html>
            """
            send_email(resident_info['email'], subject, body_html)

            admin_users = notify_role(
                ['admin_documents', 'head_admin'],
                '🔔 New Document Request',
                f'{session["fullname"]} requested {doc_type.replace("_", " ").title()}. Reference: {ref_num}',
                'document_new_request',
                link='/admin/documents'
            )
            for admin in admin_users:
                send_admin_notification_email(
                    admin['email'],
                    f'New Document Request - {ref_num}',
                    f'New {doc_type.replace("_", " ").title()} Request',
                    f'A resident has submitted a new document request.',
                    reference_no=ref_num,
                    applicant_name=session['fullname'],
                    action_type='new'
                )

        return jsonify({
            'success': True,
            'message': 'Document request submitted successfully',
            'reference_number': ref_num,
            'queuing_number': queue_num if 'queuing_number' in col_names else 'N/A',
            'qr_token': qr_token
        })
    except Exception as e:
        if conn:
            try:
                conn.close()
            except:
                pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        if conn:
            try:
                conn.close()
            except:
                pass

@app.route('/apply-permit', methods=['GET'])
@role_required('resident')
def apply_permit():
    return render_template('apply_permit.html')

@app.route('/apply-permit', methods=['POST'])
@role_required('resident')
def apply_permit_post():
    event_name = request.form.get('event_name', '').strip()
    event_description = request.form.get('event_description', '').strip()
    purpose = request.form.get('purpose', '').strip()
    contact_person = request.form.get('contact_person', '').strip()
    contact_phone = request.form.get('contact_phone', '').strip()
    event_date = request.form.get('event_date', '').strip()
    start_time = request.form.get('start_time', '').strip()[:5]
    end_time = request.form.get('end_time', '').strip()[:5]
    estimated_attendees = request.form.get('estimated_attendees', '').strip()
    venue = request.form.get('venue', '').strip()

    if not event_name or not event_date or not start_time or not end_time or not venue:
        return jsonify({'success': False, 'error': 'Please fill in all required fields.'}), 400
    if not purpose:
        return jsonify({'success': False, 'error': 'Purpose is required.'}), 400
    if not contact_person:
        return jsonify({'success': False, 'error': 'Contact person name is required.'}), 400
    if not contact_phone:
        return jsonify({'success': False, 'error': 'Contact phone number is required.'}), 400
    if start_time >= end_time:
        return jsonify({'success': False, 'error': 'End time must be after start time.'}), 400
    if start_time < '08:00' or start_time > '22:00':
        return jsonify({'success': False, 'error': 'Start time must be between 8:00 AM and 10:00 PM.'}), 400
    if end_time < '08:00' or end_time > '22:00':
        return jsonify({'success': False, 'error': 'End time must be between 8:00 AM and 10:00 PM.'}), 400

    try:
        selected_date = datetime.datetime.strptime(event_date, '%Y-%m-%d').date()
        diff_days = (selected_date - datetime.date.today()).days
        if diff_days < 3:
            return jsonify({'success': False, 'error': 'Please apply at least 3 days before the event date.'}), 400
    except ValueError:
        return jsonify({'success': False, 'error': 'Invalid date format.'}), 400

    file_data = None
    if 'requirement' in request.files:
        file_data = save_uploaded_file(request.files['requirement'])

    # ✅ VALID ID UPLOAD PARA SA PERMIT
    valid_id_data = None
    if 'valid_id' in request.files:
        uploaded_id = request.files['valid_id']
        if uploaded_id and uploaded_id.filename:
            valid_id_data = save_uploaded_file(uploaded_id)
            if not valid_id_data:
                return jsonify({'success': False, 'error': 'Invalid Valid ID file type. Allowed: JPG, PNG, PDF'}), 400
        else:
            return jsonify({'success': False, 'error': 'Valid ID is required. Please upload a clear photo of your ID.'}), 400
    else:
        return jsonify({'success': False, 'error': 'Valid ID is required. Please upload a clear photo of your ID.'}), 400

    ref_num = f"BP-{datetime.datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"
    queue_num = get_next_queue_number('event_permits', venue)

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT id FROM event_permits
            WHERE venue = %s AND event_date = %s AND status = 'approved'
              AND start_time < %s AND end_time > %s
            LIMIT 1
        """, (venue, event_date, end_time, start_time))
        if cursor.fetchone():
            return jsonify({'success': False, 'error': 'This time slot is already taken by an approved event at this venue.'}), 409

        pending_warning = None
        cursor.execute("""
            SELECT id, start_time, end_time FROM event_permits
            WHERE venue = %s AND event_date = %s AND status = 'pending'
              AND start_time < %s AND end_time > %s
            LIMIT 1
        """, (venue, event_date, end_time, start_time))
        pending_conflict = cursor.fetchone()
        if pending_conflict:
            cs = str(pending_conflict['start_time'])[:5]
            ce = str(pending_conflict['end_time'])[:5]
            pending_warning = f'There is a pending permit for this slot ({cs} - {ce}). You may still apply, but it could conflict if approved.'

        cursor.execute("""
            INSERT INTO event_permits (
                user_id, event_name, event_description, purpose,
                contact_person, contact_phone,
                event_date, start_time, end_time, estimated_attendees, venue,
                status, requirements_file, reference_number, queuing_number,
                valid_id_path
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
        """, (
            session['user_id'], event_name, event_description, purpose,
            contact_person, contact_phone,
            event_date, start_time, end_time,
            estimated_attendees if estimated_attendees else 0,
            venue, file_data, ref_num, queue_num, valid_id_data
        ))
        conn.commit()

        create_notification(
            session['user_id'],
            '🎉 Permit Application Submitted',
            f'Your event permit "{event_name}" has been submitted for review. Reference: {ref_num} | Queue: {queue_num}',
            'permit_submitted',
            link='/my-requests'
        )

        court_role = get_court_role_by_venue(venue)
        admin_roles = ['head_admin']
        if court_role:
            admin_roles.append(court_role)

        admin_users = notify_role(
            admin_roles,
            '🔔 New Permit Request',
            f'{session["fullname"]} submitted a permit for "{event_name}" at {venue}. Reference: {ref_num}',
            'permit_new_request',
            link='/admin/events'
        )

        cursor.execute("SELECT first_name, email FROM users WHERE id = %s", (session['user_id'],))
        resident = cursor.fetchone()

        if resident:
            subject = f"Event Permit Application Received - {ref_num}"
            body_html = f"""
            <html><body style="font-family:Arial,sans-serif;padding:20px;">
                <h2 style="color:#0f3d2a;">🎉 Event Permit Application Received</h2>
                <p>Hello <strong>{esc(resident['first_name'])}</strong>,</p>
                <p>Natanggap na namin ang iyong event permit application. Ipro-process na ito ng aming Court Admin.</p>
                <table style="background:#f4f8f5;padding:15px;border-radius:10px;margin:20px 0;">
                    <tr><td><strong>Event:</strong> {esc(event_name)}</td></tr>
                    <tr><td><strong>Date:</strong> {esc(event_date)}</td></tr>
                    <tr><td><strong>Time:</strong> {esc(start_time)} - {esc(end_time)}</td></tr>
                    <tr><td><strong>Venue:</strong> {esc(venue)}</td></tr>
                    <tr><td><strong>Reference No:</strong> {ref_num}</td></tr>
                    <tr><td><strong>Queue No:</strong> {queue_num}</td></tr>
                    <tr><td><strong>Status:</strong> <span style="color:#d97706;">PENDING</span></td></tr>
                </table>
            </body></html>
            """
            send_email(resident['email'], subject, body_html)

        return jsonify({
            'success': True,
            'message': 'Permit application submitted successfully',
            'reference_number': ref_num,
            'queuing_number': queue_num,
            'event_name': event_name,
            'event_date': event_date,
            'start_time': start_time,
            'end_time': end_time,
            'venue': venue,
            'warning': pending_warning
        }), 201
    except mysql.connector.Error as e:
        return jsonify({'success': False, 'error': f'Database error: {str(e)}'}), 500
    finally:
        conn.close()

@app.route('/api/permits/check-availability', methods=['GET'])
def check_permit_availability():
    if 'user_id' not in session:
        return jsonify({'status': 'error', 'message': 'Please login first.'}), 401
    try:
        date_str = request.args.get('date')
        start_str = request.args.get('start_time')
        end_str = request.args.get('end_time')
        venue = request.args.get('venue')

        if not all([date_str, start_str, end_str, venue]):
            return jsonify({'status': 'error', 'message': 'Missing parameters.'})

        start_time = start_str[:5]
        end_time = end_str[:5]

        if start_time >= end_time:
            return jsonify({'status': 'error', 'message': 'End time must be after start time.'})
        if start_time < '08:00' or start_time > '22:00':
            return jsonify({'status': 'error', 'message': 'Start time must be between 8:00 AM and 10:00 PM.'})
        if end_time < '08:00' or end_time > '22:00':
            return jsonify({'status': 'error', 'message': 'End time must be between 8:00 AM and 10:00 PM.'})

        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("""
            SELECT id, start_time, end_time FROM event_permits
            WHERE venue = %s AND event_date = %s AND status = 'approved'
              AND start_time < %s AND end_time > %s
            LIMIT 1
        """, (venue, date_str, end_time, start_time))
        approved_conflict = cursor.fetchone()
        if approved_conflict:
            cs = str(approved_conflict['start_time'])[:5]
            ce = str(approved_conflict['end_time'])[:5]
            conn.close()
            return jsonify({'status': 'blocked', 'message': f'This slot is already taken by an approved event ({cs} - {ce}).'})

        cursor.execute("""
            SELECT id, start_time, end_time FROM event_permits
            WHERE venue = %s AND event_date = %s AND status = 'pending'
              AND start_time < %s AND end_time > %s
            LIMIT 1
        """, (venue, date_str, end_time, start_time))
        pending_conflict = cursor.fetchone()
        conn.close()

        if pending_conflict:
            cs = str(pending_conflict['start_time'])[:5]
            ce = str(pending_conflict['end_time'])[:5]
            return jsonify({'status': 'pending_conflict', 'message': f'There is a pending permit for this slot ({cs} - {ce}). You may still apply, but it could conflict if approved.'})

        return jsonify({'status': 'available'})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': f'Server error: {str(e)}'}), 500

# ============================================================
# HEAD ADMIN DASHBOARD
# ============================================================
@app.route('/head-admin-dashboard')
def head_admin_dashboard():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Please login as Head Admin.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    # USERS
    cursor.execute("SELECT COUNT(*) as total FROM users")
    total_users = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM users WHERE role = 'resident'")
    total_residents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM users WHERE role IN ('head_admin', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4', 'admin_documents')")
    total_admins = cursor.fetchone()['total']

    # ---- Stats at pending lists = BUWAN NA ITO LANG ----
    today = datetime.date.today()
    cur_month, cur_year = today.month, today.year
    month_label = today.strftime('%B %Y')

    def month_count(table, date_col, status=None):
        sql = (f"SELECT COUNT(*) as total FROM {table} "
               f"WHERE MONTH({date_col}) = %s AND YEAR({date_col}) = %s")
        params = [cur_month, cur_year]
        if status:
            sql += " AND status = %s"
            params.append(status)
        cursor.execute(sql, tuple(params))
        return cursor.fetchone()['total']

    # DOCUMENTS (this month)
    total_requests = month_count('document_requests', 'created_at')
    docs_pending = month_count('document_requests', 'created_at', 'pending')
    docs_processing = month_count('document_requests', 'created_at', 'processing')
    docs_ready = month_count('document_requests', 'created_at', 'ready_for_pickup')
    docs_rejected = month_count('document_requests', 'created_at', 'rejected')
    docs_cancelled = month_count('document_requests', 'created_at', 'cancelled')

    # EVENTS (this month)
    total_events = month_count('event_permits', 'requested_at')
    events_pending = month_count('event_permits', 'requested_at', 'pending')
    events_approved = month_count('event_permits', 'requested_at', 'approved')
    events_rejected = month_count('event_permits', 'requested_at', 'rejected')
    events_cancelled = month_count('event_permits', 'requested_at', 'cancelled')

    # PENDING LISTS (this month)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.status = 'pending'
          AND MONTH(d.created_at) = %s AND YEAR(d.created_at) = %s
        ORDER BY d.created_at ASC
        LIMIT 5
    """, (cur_month, cur_year))
    pending_documents = cursor.fetchall()

    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.status = 'pending'
          AND MONTH(e.requested_at) = %s AND YEAR(e.requested_at) = %s
        ORDER BY e.requested_at ASC
        LIMIT 5
    """, (cur_month, cur_year))
    pending_events_list = cursor.fetchall()

    # MONTHLY DATA
    monthly_docs_data = []
    monthly_events_data = []
    current_year = datetime.date.today().year
    for month in range(1, 13):
        cursor.execute("""
            SELECT COUNT(*) as total FROM document_requests
            WHERE MONTH(created_at) = %s AND YEAR(created_at) = %s
        """, (month, current_year))
        monthly_docs_data.append(cursor.fetchone()['total'])
        cursor.execute("""
            SELECT COUNT(*) as total FROM event_permits
            WHERE MONTH(requested_at) = %s AND YEAR(requested_at) = %s
        """, (month, current_year))
        monthly_events_data.append(cursor.fetchone()['total'])

    conn.close()

    return render_template('admin/head_admin_dashboard.html',
                         total_users=total_users,
                         total_residents=total_residents,
                         total_admins=total_admins,
                         total_requests=total_requests,
                         total_events=total_events,
                         docs_pending=docs_pending,
                         docs_processing=docs_processing,
                         docs_ready=docs_ready,
                         docs_rejected=docs_rejected,
                         docs_cancelled=docs_cancelled,
                         events_pending=events_pending,
                         events_approved=events_approved,
                         events_rejected=events_rejected,
                         events_cancelled=events_cancelled,
                         pending_documents=pending_documents,
                         pending_events_list=pending_events_list,
                         monthly_docs_data=monthly_docs_data,
                         monthly_events_data=monthly_events_data,
                         month_label=month_label)

@app.route('/head-admin/all-documents')
def head_admin_all_documents():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access. Head Admin only.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) as total FROM document_requests")
    total_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'pending'")
    pending_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'processing'")
    processing_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'ready_for_pickup'")
    ready_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'rejected'")
    rejected_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'cancelled'")
    cancelled_count = cursor.fetchone()['total']
    conn.close()

    return render_template('admin/head_admin_all_documents.html',
                         documents=documents,
                         total_documents=total_documents,
                         pending_count=pending_count,
                         processing_count=processing_count,
                         ready_count=ready_count,
                         rejected_count=rejected_count,
                         cancelled_count=cancelled_count)

@app.route('/head-admin/events')
def head_admin_events():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access. Head Admin only.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        ORDER BY e.id ASC
    """)
    events = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) as total FROM event_permits")
    total_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE status = 'pending'")
    pending_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE status = 'approved'")
    approved_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE status = 'rejected'")
    rejected_count = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE status = 'cancelled'")
    cancelled_count = cursor.fetchone()['total']
    conn.close()

    return render_template('admin/head_admin_events.html',
                           
                        events=events,
                        total_events=total_events,
                        pending_count=pending_count,
                        approved_count=approved_count,
                        rejected_count=rejected_count,
                        cancelled_count=cancelled_count)

@app.route('/head-admin/events/calendar')
def head_admin_events_calendar():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access. Head Admin only.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/head_admin_events_calendar.html')

@app.route('/api/events/all-approved')
@login_required
def api_all_approved_events():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.status = 'approved'
        ORDER BY e.requested_at ASC
    """)
    events = cursor.fetchall()
    conn.close()

    result = []
    for event in events:
        result.append({
            'id': event['id'],
            'title': event['event_name'],
            'start': event['event_date'].strftime('%Y-%m-%d') if event['event_date'] else None,
            'extendedProps': {
                'status': event['status'],
                'reference': event['reference_number'] or 'N/A',
                'organizer': f"{event['first_name']} {event['last_name']}",
                'venue': event['venue'] or 'N/A',
                'attendees': event['estimated_attendees'] or 0,
                'start_time': str(event['start_time']) if event['start_time'] else '',
                'end_time': str(event['end_time']) if event['end_time'] else '',
                'purpose': event['purpose'] or 'N/A',
                'description': event['event_description'] or 'N/A',
                'remarks': event.get('admin_remarks', '') or ''
            }
        })
    return jsonify(result)

@app.route('/api/events/court/<court_role>')
@login_required
def api_events_by_court(court_role):
    if court_role not in COURT_CONFIG:
        return jsonify({'error': 'Invalid court'}), 400
    VENUE = COURT_CONFIG[court_role]['venue']

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'approved' AND e.event_date >= CURDATE()
        ORDER BY e.requested_at ASC
    """, (VENUE,))
    events = cursor.fetchall()
    conn.close()

    result = []
    for event in events:
        result.append({
            'id': event['id'],
            'title': event['event_name'],
            'start': event['event_date'].strftime('%Y-%m-%d') if event['event_date'] else None,
            'extendedProps': {
                'status': event['status'],
                'reference': event['reference_number'] or 'N/A',
                'organizer': f"{event['first_name']} {event['last_name']}",
                'venue': event['venue'] or 'N/A',
                'attendees': event['estimated_attendees'] or 0,
                'start_time': str(event['start_time']) if event['start_time'] else '',
                'end_time': str(event['end_time']) if event['end_time'] else '',
                'purpose': event['purpose'] or 'N/A',
                'remarks': event.get('admin_remarks', '') or ''
            }
        })
    return jsonify(result)

@app.route('/api/events/approved')
def api_approved_events():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.status = 'approved'
        ORDER BY e.requested_at ASC
    """)
    events = cursor.fetchall()
    conn.close()

    now = datetime.datetime.now()
    today = now.date()

    result = []
    for event in events:
        event_date = event['event_date']
        end_time = event['end_time']

        is_done = False
        try:
            if event_date and end_time:
                if hasattr(end_time, 'total_seconds'):
                    sec = int(end_time.total_seconds())
                    end_dt = datetime.datetime.combine(
                        event_date, datetime.time(sec // 3600, (sec % 3600) // 60)
                    )
                else:
                    end_dt = datetime.datetime.combine(
                        event_date,
                        datetime.datetime.strptime(str(end_time), '%H:%M:%S').time()
                    )
                is_done = end_dt < now
            elif event_date:
                is_done = event_date < today
        except Exception as ex:
            print(f"Date parse warning: {ex}")
            is_done = False

        result.append({
            'id': event['id'],
            'title': event['event_name'],
            'date': event['event_date'].strftime('%Y-%m-%d') if event['event_date'] else None,
            'start_time': str(event['start_time']) if event['start_time'] else '',
            'end_time': str(event['end_time']) if event['end_time'] else '',
            'venue': event['venue'] or 'N/A',
            'attendees': event['estimated_attendees'] or 0,
            'organizer': f"{event['first_name']} {event['last_name']}",
            'reference': event['reference_number'] or 'N/A',
            'description': event['event_description'] or 'N/A',
            'is_done': is_done
        })
    return jsonify(result)

@app.route('/sec-admin-dashboard')
def sec_admin_dashboard():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Please login as Documents Admin.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT COUNT(*) as total FROM document_requests")
    total_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'pending'")
    pending_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'processing'")
    processing_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'ready_for_pickup'")
    ready_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'rejected'")
    rejected_documents = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE status = 'cancelled'")
    cancelled_documents = cursor.fetchone()['total']

    weekly_data = []
    for i in range(6, -1, -1):
        date = datetime.date.today() - datetime.timedelta(days=i)
        cursor.execute("SELECT COUNT(*) as total FROM document_requests WHERE DATE(created_at) = %s", (date,))
        weekly_data.append(cursor.fetchone()['total'])

    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.status = 'pending'
       ORDER BY d.created_at ASC
        LIMIT 5
    """)
    recent_pending = cursor.fetchall()
    conn.close()

    return render_template('admin/sec_admin_dashboard.html',
                         total_documents=total_documents,
                         pending_documents=pending_documents,
                         processing_documents=processing_documents,
                         ready_documents=ready_documents,
                         rejected_documents=rejected_documents,
                         cancelled_documents=cancelled_documents,
                         weekly_data=weekly_data,
                         recent_pending=recent_pending)

@app.route('/admin/documents')
def admin_documents():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_documents.html', documents=documents)

@app.route('/admin/documents/clearance')
def admin_documents_clearance():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.document_type = 'clearance'
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_documents_clearance.html', documents=documents)

@app.route('/admin/documents/ready-for-pickup')
def admin_documents_ready():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.status IN ('processing', 'ready_for_pickup')
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_ready_pickup.html', documents=documents)

@app.route('/admin/upload-final-document', methods=['POST'])
def upload_final_document():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        return jsonify({'error': 'Unauthorized'}), 401

    doc_id = request.form.get('doc_id')
    if not doc_id:
        return jsonify({'error': 'Document ID missing'}), 400
    if 'completed_file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400
    file = request.files['completed_file']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    filename = save_uploaded_file(file)
    if not filename:
        return jsonify({'error': 'Invalid file type'}), 400

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        UPDATE document_requests
        SET status = 'ready_for_pickup', completed_file = %s, completed_at = NOW()
        WHERE id = %s
    """, (filename, doc_id))
    conn.commit()

    cursor.execute("""
        SELECT u.email, u.first_name, d.document_type, d.reference_number, d.user_id
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = %s
    """, (doc_id,))
    user_info = cursor.fetchone()
    conn.close()

    if user_info:
        subject = f"Your Document is Ready for Pickup! - {user_info['reference_number']}"
        body_html = f"""
        <html><body style="font-family:Arial; padding:20px;">
            <h2 style="color:#0f3d2a;">✅ Ready for Pickup!</h2>
            <p>Hello <strong>{esc(user_info['first_name'])}</strong>,</p>
            <p>Ang iyong <strong>{esc(user_info['document_type'].replace('_', ' ').title())}</strong> ay ready na for pickup sa Barangay Hall.</p>
            <p><strong>Reference:</strong> {esc(user_info['reference_number'])}</p>
            <p>Paki-bring ang iyong QR Code o Reference Number para ma-verify.</p>
        </body></html>
        """
        send_email(user_info['email'], subject, body_html)

        create_notification(
            user_info['user_id'],
            '✅ Ready for Pickup',
            f'Your {user_info["document_type"].replace("_", " ").title()} is now ready for pickup. Reference: {user_info["reference_number"]}',
            'document_ready',
            link='/my-requests'
        )

    return jsonify({'success': True, 'message': 'Document uploaded and user notified.'})

@app.route('/admin/documents/indigency')
def admin_documents_indigency():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.document_type = 'indigency'
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_documents_indigency.html', documents=documents)

@app.route('/admin/documents/residency')
def admin_documents_residency():
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.document_type = 'proof_residency'
       ORDER BY d.created_at ASC
    """)
    documents = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_documents_residency.html', documents=documents)

# ============================================================
# COURT DASHBOARDS (HELPER)
# ============================================================
def _format_event_times(events):
    for event in events:
        if event.get('start_time') and hasattr(event['start_time'], 'total_seconds'):
            total_seconds = int(event['start_time'].total_seconds())
            event['start_time'] = f"{total_seconds // 3600:02d}:{(total_seconds % 3600) // 60:02d}"
        if event.get('end_time') and hasattr(event['end_time'], 'total_seconds'):
            total_seconds = int(event['end_time'].total_seconds())
            event['end_time'] = f"{total_seconds // 3600:02d}:{(total_seconds % 3600) // 60:02d}"
        if event.get('event_date') and hasattr(event['event_date'], 'strftime'):
            event['event_date'] = event['event_date'].strftime('%Y-%m-%d')
    return events

def _render_court_dashboard(role):
    if 'user_id' not in session or session.get('role') != role:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    config = COURT_CONFIG.get(role)
    if not config:
        flash('Invalid court role.', 'danger')
        return redirect(url_for('login'))
    VENUE = config['venue']

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE venue = %s", (VENUE,))
    total_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE venue = %s AND status = 'pending'", (VENUE,))
    pending_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE venue = %s AND status = 'approved'", (VENUE,))
    approved_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE venue = %s AND status = 'rejected'", (VENUE,))
    rejected_events = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM event_permits WHERE venue = %s AND status = 'cancelled'", (VENUE,))
    cancelled_events = cursor.fetchone()['total']

    monthly_data = []
    current_year = datetime.date.today().year
    for month in range(1, 13):
        cursor.execute("""
            SELECT COUNT(*) as total FROM event_permits
            WHERE venue = %s AND MONTH(event_date) = %s AND YEAR(event_date) = %s
        """, (VENUE, month, current_year))
        monthly_data.append(cursor.fetchone()['total'])

    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'pending'
        ORDER BY e.id ASC
    """, (VENUE,))
    pending_events_list = cursor.fetchall()
    conn.close()

    return render_template(config['dashboard_template'],
                         total_events=total_events,
                         pending_events=pending_events,
                         approved_events=approved_events,
                         rejected_events=rejected_events,
                         cancelled_events=cancelled_events,
                         monthly_data=monthly_data,
                         pending_events_list=pending_events_list,
                         court_config=config)

def _render_court_pending(role):
    if 'user_id' not in session or session.get('role') != role:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    config = COURT_CONFIG.get(role)
    if not config:
        flash('Invalid court role.', 'danger')
        return redirect(url_for('login'))
    VENUE = config['venue']

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'pending'
        ORDER BY e.requested_at ASC
    """, (VENUE,))
    pending_events = cursor.fetchall()
    conn.close()
    pending_events = _format_event_times(pending_events)
    return render_template(config['pending_template'],
                         pending_events=pending_events,
                         court_config=config)

def _render_court_reviewed(role):
    if 'user_id' not in session or session.get('role') != role:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    config = COURT_CONFIG.get(role)
    if not config:
        flash('Invalid court role.', 'danger')
        return redirect(url_for('login'))
    VENUE = config['venue']

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'approved'
        ORDER BY e.event_date ASC
    """, (VENUE,))
    approved_events = cursor.fetchall()
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'rejected'
        ORDER BY e.event_date ASC
    """, (VENUE,))
    rejected_events = cursor.fetchall()
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'cancelled'
        ORDER BY e.event_date ASC
    """, (VENUE,))
    cancelled_events = cursor.fetchall()
    conn.close()
    _format_event_times(approved_events)
    _format_event_times(rejected_events)
    _format_event_times(cancelled_events)
    return render_template(config['reviewed_template'],
                         approved_events=approved_events,
                         rejected_events=rejected_events,
                         cancelled_events=cancelled_events,
                         court_config=config)

# ============================================================
# COURT ROUTES (1-4)
# ============================================================
@app.route('/court1/dashboard')
def court1_dashboard():
    return _render_court_dashboard('admin_court_1')

@app.route('/court1/pending')
def court1_pending():
    return _render_court_pending('admin_court_1')

@app.route('/court1/reviewed')
def court1_reviewed():
    return _render_court_reviewed('admin_court_1')

@app.route('/court1/calendar')
def court1_calendar():
    if 'user_id' not in session or session.get('role') != 'admin_court_1':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/admin_court1_calendar.html')

@app.route('/court1/activity-logs')
def court1_activity_logs():
    if 'user_id' not in session or session.get('role') != 'admin_court_1':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT l.*, u.first_name, u.last_name
        FROM admin_activity_logs l
        JOIN users u ON l.admin_id = u.id
        WHERE l.admin_id = %s
        ORDER BY l.created_at DESC
        LIMIT 50
    """, (session['user_id'],))
    logs = cursor.fetchall()
    conn.close()
    return render_template('admin/admin_court1_activity_logs.html', logs=logs)

@app.route('/court2/dashboard')
def court2_dashboard():
    return _render_court_dashboard('admin_court_2')

@app.route('/court2/pending')
def court2_pending():
    return _render_court_pending('admin_court_2')

@app.route('/court2/reviewed')
def court2_reviewed():
    return _render_court_reviewed('admin_court_2')

@app.route('/court2/calendar')
def court2_calendar():
    if 'user_id' not in session or session.get('role') != 'admin_court_2':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/admin_court2_calendar.html')

@app.route('/court2/activity-logs')
def court2_activity_logs():
    if 'user_id' not in session or session.get('role') != 'admin_court_2':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT l.*, u.first_name, u.last_name
        FROM admin_activity_logs l
        JOIN users u ON l.admin_id = u.id
        WHERE l.admin_id = %s
        ORDER BY l.created_at DESC
        LIMIT 50
    """, (session['user_id'],))
    logs = cursor.fetchall()
    conn.close()
    return render_template('admin/admin_court2_activity_logs.html', logs=logs)

@app.route('/court3/dashboard')
def court3_dashboard():
    return _render_court_dashboard('admin_court_3')

@app.route('/court3/pending')
def court3_pending():
    return _render_court_pending('admin_court_3')

@app.route('/court3/reviewed')
def court3_reviewed():
    return _render_court_reviewed('admin_court_3')

@app.route('/court3/calendar')
def court3_calendar():
    if 'user_id' not in session or session.get('role') != 'admin_court_3':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/admin_court3_calendar.html')

@app.route('/court3/activity-logs')
def court3_activity_logs():
    if 'user_id' not in session or session.get('role') != 'admin_court_3':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT l.*, u.first_name, u.last_name
        FROM admin_activity_logs l
        JOIN users u ON l.admin_id = u.id
        WHERE l.admin_id = %s
        ORDER BY l.created_at DESC
        LIMIT 50
    """, (session['user_id'],))
    logs = cursor.fetchall()
    conn.close()
    return render_template('admin/admin_court3_activity_logs.html', logs=logs)

@app.route('/court4/dashboard')
def court4_dashboard():
    return _render_court_dashboard('admin_court_4')

@app.route('/court4/pending')
def court4_pending():
    return _render_court_pending('admin_court_4')

@app.route('/court4/reviewed')
def court4_reviewed():
    return _render_court_reviewed('admin_court_4')

@app.route('/court4/calendar')
def court4_calendar():
    if 'user_id' not in session or session.get('role') != 'admin_court_4':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/admin_court4_calendar.html')

@app.route('/court4/activity-logs')
def court4_activity_logs():
    if 'user_id' not in session or session.get('role') != 'admin_court_4':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT l.*, u.first_name, u.last_name
        FROM admin_activity_logs l
        JOIN users u ON l.admin_id = u.id
        WHERE l.admin_id = %s
        ORDER BY l.created_at DESC
        LIMIT 50
    """, (session['user_id'],))
    logs = cursor.fetchall()
    conn.close()
    return render_template('admin/admin_court4_activity_logs.html', logs=logs)

# ============================================================
# API: COURT EVENTS
# ============================================================
@app.route('/api/court1/events')
def api_court1_events():
    if 'user_id' not in session or session.get('role') != 'admin_court_1':
        return jsonify({'error': 'Unauthorized'}), 401
    return _get_court_events('admin_court_1')

@app.route('/api/court2/events')
def api_court2_events():
    if 'user_id' not in session or session.get('role') != 'admin_court_2':
        return jsonify({'error': 'Unauthorized'}), 401
    return _get_court_events('admin_court_2')

@app.route('/api/court3/events')
def api_court3_events():
    if 'user_id' not in session or session.get('role') != 'admin_court_3':
        return jsonify({'error': 'Unauthorized'}), 401
    return _get_court_events('admin_court_3')

@app.route('/api/court4/events')
def api_court4_events():
    if 'user_id' not in session or session.get('role') != 'admin_court_4':
        return jsonify({'error': 'Unauthorized'}), 401
    return _get_court_events('admin_court_4')

def _get_court_events(role):
    config = COURT_CONFIG.get(role)
    if not config:
        return jsonify({'error': 'Invalid court'}), 400
    VENUE = config['venue']

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    # ✅ Approved lang (walang date filter — kasama pati past)
    cursor.execute("""
        SELECT e.*, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.venue = %s AND e.status = 'approved'
        ORDER BY e.event_date ASC
    """, (VENUE,))
    events = cursor.fetchall()
    conn.close()

    now = datetime.datetime.now()
    today = now.date()

    result = []
    for event in events:
        event_date = event['event_date']
        end_time = event['end_time']

        # ✅ Check kung past/done na (tapos na ang event oras)
        is_done = False
        try:
            if event_date and end_time:
                if hasattr(end_time, 'total_seconds'):
                    sec = int(end_time.total_seconds())
                    end_dt = datetime.datetime.combine(event_date, datetime.time(sec // 3600, (sec % 3600) // 60))
                else:
                    end_dt = datetime.datetime.combine(event_date, datetime.datetime.strptime(str(end_time), '%H:%M:%S').time())
                is_done = end_dt < now
            elif event_date:
                is_done = event_date < today
        except Exception as ex:
            print(f"Date parse warning: {ex}")
            is_done = False

        # ✅ Kulay lang ang nagdi-distinguish — WALANG prefix sa title
        if is_done:
            bg_color = '#94a3b8'   # gray
            border_color = '#64748b'
        else:
            bg_color = '#1a5d3a'   # green
            border_color = '#0d2b1e'

        result.append({
            'id': event['id'],
            'title': event['event_name'] or 'Untitled',
            'start': event_date.strftime('%Y-%m-%d') if event_date else None,
            'backgroundColor': bg_color,
            'borderColor': border_color,
            'textColor': '#ffffff',
            'extendedProps': {
                'status': event['status'],
                'is_done': is_done,
                'reference': event['reference_number'] or 'N/A',
                'organizer': f"{event['first_name']} {event['last_name']}",
                'venue': event['venue'] or 'N/A',
                'attendees': event['estimated_attendees'] or 0,
                'start_time': str(event['start_time']) if event['start_time'] else '',
                'end_time': str(event['end_time']) if event['end_time'] else '',
                'purpose': event['purpose'] or 'N/A',
                'description': event.get('event_description', '') or 'N/A',
                'admin_remarks': event.get('admin_remarks', '') or ''
            }
        })
    return jsonify(result)

# ============================================================
# API: UPDATE EVENT STATUS
# ============================================================
@app.route('/api/court1/event/<int:event_id>/update-status', methods=['POST'])
def court1_update_event_status(event_id):
    if 'user_id' not in session or session.get('role') != 'admin_court_1':
        return jsonify({'error': 'Unauthorized'}), 401
    return _update_event_status(event_id)

@app.route('/api/court2/event/<int:event_id>/update-status', methods=['POST'])
def court2_update_event_status(event_id):
    if 'user_id' not in session or session.get('role') != 'admin_court_2':
        return jsonify({'error': 'Unauthorized'}), 401
    return _update_event_status(event_id)

@app.route('/api/court3/event/<int:event_id>/update-status', methods=['POST'])
def court3_update_event_status(event_id):
    if 'user_id' not in session or session.get('role') != 'admin_court_3':
        return jsonify({'error': 'Unauthorized'}), 401
    return _update_event_status(event_id)

@app.route('/api/court4/event/<int:event_id>/update-status', methods=['POST'])
def court4_update_event_status(event_id):
    if 'user_id' not in session or session.get('role') != 'admin_court_4':
        return jsonify({'error': 'Unauthorized'}), 401
    return _update_event_status(event_id)

def _update_event_status(event_id):
    data = request.json
    status = data.get('status')
    remarks = data.get('remarks', '').strip()

    if status not in ['approved', 'rejected']:
        return jsonify({'error': 'Invalid status'}), 400

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.event_name, e.event_date, e.start_time, e.end_time, e.venue,
               u.email, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.id = %s
    """, (event_id,))
    event_data = cursor.fetchone()

    if not event_data:
        conn.close()
        return jsonify({'error': 'Event not found'}), 404

    # Court admin: sariling venue lang
    expected_venue = COURT_CONFIG.get(session.get('role'), {}).get('venue')
    if expected_venue and event_data['venue'] != expected_venue:
        conn.close()
        return jsonify({'error': 'Unauthorized. This event belongs to another court.'}), 403

    cursor.execute("""
        UPDATE event_permits SET status = %s, admin_remarks = %s WHERE id = %s AND status = 'pending'
    """, (status, remarks, event_id))
    if cursor.rowcount == 0:
        conn.close()
        return jsonify({'error': 'Only pending permits can be updated.'}), 400
    conn.commit()

    if event_data:
        event_name = event_data["event_name"]
        safe_remarks = remarks or "N/A"
        details = f'Event permit "{event_name}" {status} - Remarks: {safe_remarks}'
        cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (session['user_id'], status, event_id, details))
        conn.commit()

    if event_data:
        status_text = "APPROVED ✅" if status == 'approved' else "REJECTED ❌"
        color = "#059669" if status == 'approved' else "#dc2626"
        bg_color = "#ecfdf5" if status == 'approved' else "#fef2f2"
        icon = "✅" if status == 'approved' else "❌"

        subject = f"Event Permit {status.upper()} - Barangay Sto. Nino"

        # ✅ ESCAPE user-supplied values (bagong 2 linya)
        safe = {k: esc(str(v)) for k, v in event_data.items()}
        remarks_html = esc(remarks or 'N/A')

        body_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;background:#ecfdf5;">
        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
            <h2 style="color:{color};">Event Permit {status_text}</h2>
            <p>Hello <strong>{safe['first_name']}</strong>,</p>
            <p>Your event permit application has been processed.</p>
            <table style="background:{bg_color};border-left:4px solid {color};padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                <tr><td style="color:#334155;font-size:14px;line-height:1.7;">
                    <strong>Event:</strong> {safe['event_name']}<br>
                    <strong>Date:</strong> {safe['event_date']}<br>
                    <strong>Time:</strong> {safe['start_time']} - {safe['end_time']}<br>
                    <strong>Venue:</strong> {safe['venue']}<br>
                    <strong>Remarks:</strong> {remarks_html}
                </td></tr>
            </table>
        </div>
        </body></html>
        """
        send_email(event_data['email'], subject, body_html)

        cursor.execute("SELECT user_id FROM event_permits WHERE id = %s", (event_id,))
        permit_owner = cursor.fetchone()
        if permit_owner:
            create_notification(
                permit_owner['user_id'],
                f'{icon} Permit {status.title()}',
                f'Your permit for "{safe["event_name"]}" has been {status}. {("Remarks: " + remarks_html) if remarks_html else ""}',
                f'permit_{status}',
                link='/my-requests'
            )

    conn.close()
    return jsonify({'success': True, 'message': f'Event {status} successfully'})

# ============================================================
# API: CHECK DUPLICATE EVENT (Court Admin 1-4 + Documents Admin)
# ============================================================
@app.route('/api/check-duplicate-event/<int:event_id>', methods=['GET'])
@login_required
def check_duplicate_event(event_id):
    """Check if there are similar events (same venue, date, overlapping time)."""
    role = session.get('role')
    
    # Allow: Court Admins 1-4 at Documents Admin
    allowed_roles = ['admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4', 'admin_documents']
    if role not in allowed_roles:
        return jsonify({'error': 'Unauthorized. Admin access only.'}), 401
    
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    
    try:
        # Get current event details
        cursor.execute("""
            SELECT e.*, u.first_name, u.last_name
            FROM event_permits e
            JOIN users u ON e.user_id = u.id
            WHERE e.id = %s
        """, (event_id,))
        current_event = cursor.fetchone()
        
        if not current_event:
            return jsonify({'error': 'Event not found'}), 404
        
        # Check kung may duplicate (same venue, same date, overlapping time)
        # Statuses to check: approved, pending
        cursor.execute("""
            SELECT e.*, u.first_name, u.last_name, u.email
            FROM event_permits e
            JOIN users u ON e.user_id = u.id
            WHERE e.venue = %s 
              AND e.event_date = %s 
              AND e.id != %s
              AND e.status IN ('pending')
              AND e.start_time < %s 
              AND e.end_time > %s
            ORDER BY e.requested_at DESC
        """, (
            current_event['venue'],
            current_event['event_date'],
            event_id,
            current_event['end_time'],
            current_event['start_time']
        ))
        duplicates = cursor.fetchall()
        
        # Format response
        result = []
        for dup in duplicates:
            result.append({
                'id': dup['id'],
                'event_name': dup['event_name'],
                'event_date': str(dup['event_date']),
                'start_time': str(dup['start_time'])[:5],
                'end_time': str(dup['end_time'])[:5],
                'venue': dup['venue'],
                'organizer': f"{dup['first_name']} {dup['last_name']}",
                'reference': dup['reference_number'] or 'N/A',
                'status': dup['status'],
                'purpose': dup.get('purpose') or 'N/A'
            })
        
        print(f"\n🔍 DUPLICATE CHECK for event {event_id}: {len(result)} duplicate(s) found")
        
        return jsonify({
            'success': True,
            'has_duplicates': len(result) > 0,
            'count': len(result),
            'duplicates': result,
            'current_event': {
                'id': current_event['id'],
                'event_name': current_event['event_name'],
                'event_date': str(current_event['event_date']),
                'start_time': str(current_event['start_time'])[:5],
                'end_time': str(current_event['end_time'])[:5],
                'venue': current_event['venue']
            }
        })
        
    except Exception as e:
        print(f"Check duplicate error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()



@app.route('/api/event/<int:event_id>/update-status', methods=['POST'])
def update_event_status(event_id):
    # head_admin at court admins lang (hindi kasama ang admin_documents)
    if 'user_id' not in session or session.get('role') not in (['head_admin'] + COURT_ROLES):
        return jsonify({'error': 'Unauthorized'}), 401

    data = request.json
    status = data.get('status')
    remarks = data.get('remarks', '').strip()

    if status not in ['approved', 'rejected']:
        return jsonify({'error': 'Invalid status'}), 400
    
    # ✅ Log warning kung may duplicates (para sa terminal)
    if status == 'approved':
        conn_dup = get_db()
        cur_dup = conn_dup.cursor(dictionary=True)
        try:
            cur_dup.execute("SELECT * FROM event_permits WHERE id = %s", (event_id,))
            current_ev = cur_dup.fetchone()
            if current_ev:
                cur_dup.execute("""
                    SELECT e.event_name, e.start_time, e.end_time, e.status
                    FROM event_permits e
                    WHERE e.venue = %s AND e.event_date = %s AND e.id != %s
                      AND e.status IN ('approved', 'pending')
                      AND e.start_time < %s AND e.end_time > %s
                """, (current_ev['venue'], current_ev['event_date'], event_id,
                      current_ev['end_time'], current_ev['start_time']))
                dups = cur_dup.fetchall()
                if dups:
                    print(f"\n⚠️ DUPLICATE WARNING: Event {event_id} has {len(dups)} duplicate(s)")
                    for d in dups:
                        print(f"   - {d['event_name']} ({str(d['start_time'])[:5]}-{str(d['end_time'])[:5]}) [{d['status']}]")
        finally:
            conn_dup.close()

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT e.event_name, e.event_date, e.start_time, e.end_time, e.venue,
               u.email, u.first_name, u.last_name
        FROM event_permits e
        JOIN users u ON e.user_id = u.id
        WHERE e.id = %s
    """, (event_id,))
    event_data = cursor.fetchone()

    if not event_data:
        conn.close()
        return jsonify({'error': 'Event not found'}), 404

    if event_data:
        current_role = session.get('role')
        if current_role in COURT_CONFIG:
            if COURT_CONFIG[current_role]['venue'] != event_data['venue']:
                conn.close()
                return jsonify({'error': 'Unauthorized. This event belongs to another court.'}), 403

    cursor.execute("""
        UPDATE event_permits SET status = %s, admin_remarks = %s WHERE id = %s AND status = 'pending'
    """, (status, remarks, event_id))
    if cursor.rowcount == 0:
        conn.close()
        return jsonify({'error': 'Only pending permits can be updated.'}), 400
    conn.commit()
    conn.close()

    if event_data:
        status_text = "APPROVED ✅" if status == 'approved' else "REJECTED ❌"
        color = "#059669" if status == 'approved' else "#dc2626"
        bg_color = "#ecfdf5" if status == 'approved' else "#fef2f2"
        icon = "✅" if status == 'approved' else "❌"

        subject = f"Event Permit {status.upper()} - Barangay Sto. Nino"

        # ✅ ESCAPE user-supplied values (bagong 2 linya)
        safe = {k: esc(str(v)) for k, v in event_data.items()}
        remarks_html = esc(remarks or 'N/A')

        body_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;background:#ecfdf5;">
        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
            <h2 style="color:{color};">Event Permit {status_text}</h2>
            <p>Hello <strong>{safe['first_name']}</strong>,</p>
            <p>Your event permit application has been processed.</p>
            <table style="background:{bg_color};border-left:4px solid {color};padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                <tr><td style="color:#334155;font-size:14px;line-height:1.7;">
                    <strong>Event:</strong> {safe['event_name']}<br>
                    <strong>Date:</strong> {safe['event_date']}<br>
                    <strong>Time:</strong> {safe['start_time']} - {safe['end_time']}<br>
                    <strong>Venue:</strong> {safe['venue']}<br>
                    <strong>Remarks:</strong> {remarks_html}
                </td></tr>
            </table>
        </div>
        </body></html>
        """
        send_email(event_data['email'], subject, body_html)

    return jsonify({'success': True, 'message': f'Event permit {status} successfully'})

# ============================================================
# ACTIVITY LOGS
# ============================================================
@app.route('/admin/activity-logs')
def admin_activity_logs():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    role = session.get('role')
    
    if role == 'head_admin':
        # Admin accounts lang: INNER JOIN + role filter para walang residents
        # (at walang deleted users na admin_id = NULL) sa logs
        placeholders = ','.join(['%s'] * len(ADMIN_ROLES))
        cursor.execute(f"""
            SELECT l.*, u.first_name, u.last_name, u.role
            FROM admin_activity_logs l
            INNER JOIN users u ON l.admin_id = u.id
            WHERE u.role IN ({placeholders})
            ORDER BY l.created_at DESC
            LIMIT 100
        """, tuple(ADMIN_ROLES))
        logs = cursor.fetchall()
        conn.close()
        return render_template('admin/head_admin_activity_logs.html', logs=logs)
        
    cursor.execute("""
        SELECT l.*, u.first_name, u.last_name
        FROM admin_activity_logs l
        LEFT JOIN users u ON l.admin_id = u.id
        WHERE l.admin_id = %s
        ORDER BY l.created_at DESC
        LIMIT 50
    """, (session['user_id'],))
    logs = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_activity_logs.html', logs=logs)

@app.route('/admin/update-document-status/<int:doc_id>', methods=['POST'])
def update_document_status(doc_id):
    if 'user_id' not in session or session.get('role') != 'admin_documents':
        return jsonify({'error': 'Unauthorized'}), 401

    data = request.json
    status = data.get('status')
    remarks = data.get('remarks', '').strip()

    if status not in ['processing', 'rejected']:
        return jsonify({'error': 'Invalid status'}), 400

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        UPDATE document_requests SET status = %s, admin_remarks = %s
        WHERE id = %s AND status IN ('pending', 'processing')
    """, (status, remarks, doc_id))
    if cursor.rowcount == 0:
        conn.close()
        return jsonify({'error': 'Only pending or processing requests can be updated.'}), 400
    conn.commit()

    cursor.execute("""
        INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
        VALUES (%s, %s, %s, %s)
    """, (session['user_id'], status, doc_id, f'Document {status} - Remarks: {remarks}'))
    conn.commit()

    cursor.execute("""
        SELECT u.email, u.first_name, u.last_name, d.document_type, d.user_id, d.reference_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = %s
    """, (doc_id,))
    user_data = cursor.fetchone()
    conn.close()

    if user_data:
        if status == 'processing':
            status_text = "PROCESSING ⏳"
            color = "#d97706"
            bg_color = "#fffbeb"
            icon = "⏳"
            main_message = "Your request is currently being processed. Please wait for the final document to be ready for pickup."
            subject = f"Document Request is Now Processing - Barangay Sto. Nino"
        else:
            status_text = "REJECTED ❌"
            color = "#dc2626"
            bg_color = "#fef2f2"
            icon = "❌"
            main_message = "Your request has been rejected."
            subject = f"Document Request REJECTED - Barangay Sto. Nino"

        body_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;background:#ecfdf5;">
        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
            <h2 style="color:{color};">{icon} Document {status_text}</h2>
            <p>Hello <strong>{esc(user_data['first_name'])}</strong>,</p>
            <p>{main_message}</p>
            <table style="background:{bg_color};border-left:4px solid {color};padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                <tr><td style="color:#334155;font-size:14px;line-height:1.7;">
                    <strong>Document:</strong> {esc(user_data['document_type'].replace('_', ' ').title())}<br>
                    <strong>Reference:</strong> {esc(user_data['reference_number'] or 'N/A')}<br>
                    <strong>Remarks:</strong> {esc(remarks or 'N/A')}<br>
                    <strong>Date:</strong> {datetime.datetime.now().strftime('%B %d, %Y %I:%M %p')}
                </td></tr>
            </table>
        </div>
        </body></html>
        """
        send_email(user_data['email'], subject, body_html)

        if status == 'processing':
            status_emoji = '⏳'
        elif status == 'rejected':
            status_emoji = '❌'
        else:
            status_emoji = '✅'

        create_notification(
            user_data['user_id'],
            f'{status_emoji} Document {status.title()}',
            f'Your {user_data["document_type"].replace("_", " ").title()} request is now {status}. {("Remarks: " + remarks) if remarks else ""}',
            f'document_{status}',
            link='/my-requests'
        )

    return jsonify({
        'success': True,
        'message': f'Document {status} successfully',
        'user_data': user_data
    })

@app.route('/api/admin/my-activity-logs')
def api_my_activity_logs():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized', 'logs': []}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'error': 'Unauthorized', 'logs': []}), 401
    try:
        limit = int(request.args.get('limit', 10))
        if limit > 50:
            limit = 50
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT action, details, created_at
            FROM admin_activity_logs
            WHERE admin_id = %s
            ORDER BY created_at DESC
            LIMIT %s
        """, (session['user_id'], limit))
        logs = cursor.fetchall()
        conn.close()
        for log in logs:
            if log.get('created_at'):
                log['created_at'] = log['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        return jsonify({'success': True, 'logs': logs})
    except Exception as e:
        print(f"Activity logs error: {e}")
        return jsonify({'error': str(e), 'logs': []}), 500

@app.route('/admin/document-details/<int:doc_id>')
def admin_document_details(doc_id):
    if 'user_id' not in session or session.get('role') not in ['head_admin', 'admin_documents']:
        return jsonify({'error': 'Unauthorized'}), 401

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number, u.address
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = %s
    """, (doc_id,))
    document = cursor.fetchone()
    conn.close()

    if not document:
        return jsonify({'error': 'Document not found'}), 404

    if document.get('created_at') and hasattr(document['created_at'], 'strftime'):
        document['created_at_formatted'] = document['created_at'].strftime('%b %d, %Y')
    elif document.get('created_at'):
        document['created_at_formatted'] = str(document['created_at'])

    if document.get('dob') and hasattr(document['dob'], 'strftime'):
        document['dob'] = document['dob'].strftime('%Y-%m-%d')
    if document.get('signature_date') and hasattr(document['signature_date'], 'strftime'):
        document['signature_date'] = document['signature_date'].strftime('%Y-%m-%d')

    return jsonify(document)

@app.route('/verify/<string:token>')
@login_required
def verify_document(token):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT d.*, u.first_name, u.last_name, u.email, u.contact_number
        FROM document_requests d
        JOIN users u ON d.user_id = u.id
        WHERE d.qr_token = %s
    """, (token,))
    doc = cursor.fetchone()
    conn.close()

    if not doc:
        flash('Invalid or Expired QR Code.', 'danger')
        return redirect(url_for('admin_documents'))
    if session.get('role') != 'admin_documents':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/verify_document.html', doc=doc)

@app.route('/admin/events')
def admin_events():
    if 'user_id' not in session or session.get('role') not in ['head_admin', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4']:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    role = session.get('role')
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    if role in COURT_CONFIG:
        VENUE = COURT_CONFIG[role]['venue']
        cursor.execute("""
            SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
            FROM event_permits e
            JOIN users u ON e.user_id = u.id
            WHERE e.venue = %s
            ORDER BY e.id ASC
        """, (VENUE,))
    else:
        cursor.execute("""
            SELECT e.*, u.first_name, u.last_name, u.email, u.contact_number
            FROM event_permits e
            JOIN users u ON e.user_id = u.id
            ORDER BY e.id ASC
        """)
    events = cursor.fetchall()
    conn.close()
    return render_template('admin/sec_admin_events.html', events=events)

@app.route('/user-settings')
@role_required('resident')
def user_settings():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    conn.close()
    return render_template('settings.html', user=user)

@app.route('/user-delete-account', methods=['POST'])
@role_required('resident')
def user_delete_account():
    confirm_text = request.form.get('confirm_text', '').strip()
    password = request.form.get('password', '')

    if confirm_text != 'DELETE':
        flash('Please type DELETE to confirm.', 'danger')
        return redirect(url_for('user_settings'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT password FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()

    has_password = bool(user and user['password'])
    if has_password and not password:
        conn.close()
        flash('Please enter your password.', 'danger')
        return redirect(url_for('user_settings'))

    if not user or (has_password and not safe_check_password(user['password'], password)):
        conn.close()
        flash('Password is incorrect.', 'danger')
        return redirect(url_for('user_settings'))

    user_id = session['user_id']
    try:
        cursor.execute("DELETE FROM document_requests WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM event_permits WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM notifications WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
        conn.commit()
        conn.close()
        session.clear()
        flash('Your account has been permanently deleted.', 'info')
        return redirect(url_for('login'))
    except Exception as e:
        conn.rollback()
        conn.close()
        flash(f'Error deleting account: {str(e)}', 'danger')
        return redirect(url_for('user_settings'))

@app.route('/sec-admin-settings')
def sec_admin_settings():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    return render_template('admin/sec_admin_settings.html')


# ============================================================
# REQUEST PASSWORD CHANGE (Documents Admin → Head Admin)
# ============================================================
@app.route('/request-password-change', methods=['POST'])
def request_password_change_docs_admin():
    # ✅ Payagan lahat ng secondary admin (hindi head_admin)
    allowed_requesters = ['admin_documents', 'admin_court_1', 'admin_court_2',
                          'admin_court_3', 'admin_court_4']
    if 'user_id' not in session or session.get('role') not in allowed_requesters:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))

    reason = request.form.get('reason', '').strip()

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT id, first_name, last_name, email, role FROM users WHERE id = %s",
                       (session['user_id'],))
        requester = cursor.fetchone()
        if not requester:
            flash('User not found.', 'danger')
            return redirect(url_for('secondary_admin_settings'))

        cursor.execute("SELECT id, first_name, email FROM users WHERE role = 'head_admin'")
        head_admins = cursor.fetchall()

        # ✅ Role display para sa notification at email
        role_display = {
            'admin_documents': 'Documents Admin',
            'admin_court_1': 'Court 1 Admin',
            'admin_court_2': 'Court 2 Admin',
            'admin_court_3': 'Court 3 Admin',
            'admin_court_4': 'Court 4 Admin',
        }.get(requester['role'], 'Admin')

        # Notification sa lahat ng head admin
        for ha in head_admins:
            create_notification(
                ha['id'],
                '🔐 Password Change Request',
                f'{requester["first_name"]} {requester["last_name"]} ({role_display}) requested a password change. Reason: {reason or "No reason provided"}',
                'password_change_request',
                link='/admins'
            )

        # Activity log
        cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (session['user_id'], 'password_change_request', None,
              f'{role_display} requested password change. Reason: {reason or "N/A"}'))
        conn.commit()

        # Email sa lahat ng head admin
        subject = f"Password Change Request - {role_display}"
        for ha in head_admins:
            body_html = f"""
            <!DOCTYPE html>
            <html><body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
                <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
                    <tr><td align="center">
                        <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                            <tr>
                                <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                                    <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">🔐</div>
                                    <h1 style="margin:0;color:#fff;font-size:22px;">Password Change Request</h1>
                                </td>
                            </tr>
                            <tr>
                                <td style="padding:35px 40px;">
                                    <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">Hello, {esc(ha['first_name'])}!</h2>
                                    <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">
                                        May nag-request ng password change sa admin panel.
                                    </p>
                                    <table style="background:#f8fafc;border-left:4px solid #1a5d3a;padding:20px;border-radius:10px;margin:20px 0;width:100%;">
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Name:</strong> {esc(requester['first_name'])} {esc(requester['last_name'])}</td></tr>
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Email:</strong> {esc(requester['email'])}</td></tr>
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Role:</strong> {role_display}</td></tr>
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Reason:</strong> {esc(reason or 'No reason provided')}</td></tr>
                                    </table>
                                    <p style="margin:20px 0 10px;color:#64748b;font-size:14px;">
                                        Pumunta sa <strong>Admin Management</strong> para mag-set ng bagong password.
                                    </p>
                                    <table width="100%" style="margin:25px 0 10px;"><tr><td align="center">
                                        <a href="{BASE_URL}/admins" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a 0%,#2a5298 100%);color:#fff;padding:16px 50px;text-decoration:none;border-radius:10px;font-weight:700;font-size:15px;">Go to Admin Management</a>
                                    </td></tr></table>
                                </td>
                            </tr>
                            <tr><td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:20px;text-align:center;">
                                <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                            </td></tr>
                        </table>
                    </td></tr>
                </table>
            </body></html>
            """
            send_email(ha['email'], subject, body_html)

        # ✅ Clear temp_password flag
        session['temp_password'] = False
        cursor.execute("UPDATE users SET temp_password = FALSE WHERE id = %s", (session['user_id'],))
        conn.commit()

        flash('Password change request sent to Head Admin. Please wait for their action.', 'success')
        return redirect(url_for('secondary_admin_settings'))
    except Exception as e:
        conn.rollback()
        print(f"Request password change error: {e}")
        flash(f'Error: {str(e)}', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    finally:
        conn.close()

@app.route('/admin-update-profile', methods=['POST'])
def admin_update_profile():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()
    if not first_name or not last_name:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('sec_admin_settings'))
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET first_name = %s, last_name = %s WHERE id = %s",
                   (first_name, last_name, session['user_id']))
    conn.commit()
    conn.close()
    session['fullname'] = f"{first_name} {last_name}"
    flash('Profile updated successfully!', 'success')
    return redirect(url_for('sec_admin_settings'))

@app.route('/admin-change-password', methods=['POST'])
def admin_change_password():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not current_password or not new_password or not confirm_password:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('sec_admin_settings'))
    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('sec_admin_settings'))
    if len(new_password) < 8:
        flash('New password must be at least 8 characters.', 'danger')
        return redirect(url_for('sec_admin_settings'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT password FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    if not user or not safe_check_password(user['password'], current_password):
        conn.close()
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('sec_admin_settings'))
    
    hashed_password = generate_password_hash(new_password)
    cursor.execute("""
        UPDATE users SET password = %s, temp_password = FALSE,
                         password_version = password_version + 1
        WHERE id = %s
    """, (hashed_password, session['user_id']))
    conn.commit()
    # ✅ I-update ang session
    cursor.execute("SELECT password_version FROM users WHERE id = %s", (session['user_id'],))
    new_version = cursor.fetchone()
    if new_version:
        session['password_version'] = new_version.get('password_version', 0)
        session.modified = True
    conn.close()
    session['temp_password'] = False
    flash('Password changed successfully!', 'success')
    return redirect(url_for('sec_admin_settings'))

@app.route('/secondary-admin-settings')
def secondary_admin_settings():

    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    conn.close()
    return render_template('admin/secondary_admin_settings.html', user=user)

@app.route('/secondary-admin-update-profile', methods=['POST'])
def secondary_admin_update_profile():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()
    # ✅ HINDI NA KINUKUHA ANG EMAIL — locked na
    if not first_name or not last_name:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    conn = get_db()
    cursor = conn.cursor()
    # ✅ WALANG email sa UPDATE query
    cursor.execute("UPDATE users SET first_name = %s, last_name = %s WHERE id = %s",
                   (first_name, last_name, session['user_id']))
    conn.commit()
    conn.close()
    session['fullname'] = f"{first_name} {last_name}"
    # ✅ WALANG session['email'] = email
    flash('Profile updated successfully!', 'success')
    return redirect(url_for('secondary_admin_settings'))

@app.route('/secondary-admin-change-password', methods=['POST'])
def secondary_admin_change_password():
    if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not current_password or not new_password or not confirm_password:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    if len(new_password) < 8:
        flash('New password must be at least 8 characters.', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT password FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    if not user or not safe_check_password(user['password'], current_password):
        conn.close()
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('secondary_admin_settings'))
    
    hashed_password = generate_password_hash(new_password)
    cursor.execute("""
        UPDATE users SET password = %s, temp_password = FALSE,
                         password_version = password_version + 1
        WHERE id = %s
    """, (hashed_password, session['user_id']))
    conn.commit()
    # ✅ I-update ang session
    cursor.execute("SELECT password_version FROM users WHERE id = %s", (session['user_id'],))
    new_version = cursor.fetchone()
    if new_version:
        session['password_version'] = new_version.get('password_version', 0)
        session.modified = True
    conn.close()
    session['temp_password'] = False
    flash('Password changed successfully!', 'success')
    return redirect(url_for('secondary_admin_settings'))

@app.route('/users')
def user_management():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Please login as Head Admin.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, first_name, last_name, email, contact_number, address, role, is_verified, created_at FROM users WHERE role = 'resident' ORDER BY created_at ASC")
    users = cursor.fetchall()
    conn.close()
    for user in users:
        if user.get('created_at') and hasattr(user['created_at'], 'strftime'):
            user['created_at'] = user['created_at'].strftime('%b %d, %Y')
    return render_template('admin/user_management.html', users=users)

@app.route('/update-role/<int:user_id>', methods=['POST'])
def update_user_role(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    if user_id == session['user_id']:
        flash('You cannot change your own role.', 'danger')
        return redirect(url_for('user_management'))
    new_role = request.form.get('role')
    if new_role not in ADMIN_ROLES:
        flash('Invalid role selected.', 'danger')
        return redirect(url_for('user_management'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        flash('User not found.', 'danger')
        return redirect(url_for('user_management'))
    if user['role'] not in ADMIN_ROLES:
        conn.close()
        flash('Resident accounts cannot be promoted.', 'danger')
        return redirect(url_for('user_management'))
    if user['role'] == 'head_admin':
        conn.close()
        flash('Cannot change Head Admin role.', 'danger')
        return redirect(url_for('user_management'))
    cursor.execute("UPDATE users SET role = %s WHERE id = %s", (new_role, user_id))
    conn.commit()
    conn.close()
    flash('Admin role updated successfully!', 'success')
    return redirect(url_for('user_management'))

@app.route('/api/user/<int:user_id>')
def api_get_user(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, first_name, last_name, email, contact_number, address, role, is_verified, created_at FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    conn.close()
    if not user:
        return jsonify({'error': 'User not found'}), 404
    if user.get('created_at') and hasattr(user['created_at'], 'strftime'):
        user['created_at'] = user['created_at'].strftime('%b %d, %Y')
    return jsonify(user)

@app.route('/api/user/<int:user_id>/toggle-block', methods=['POST'])
def api_toggle_block(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot block yourself'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, is_verified FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'User not found'}), 404
    new_status = not user['is_verified']
    cursor.execute("UPDATE users SET is_verified = %s WHERE id = %s", (new_status, user_id))
    conn.commit()
    conn.close()
    status_text = 'unblocked' if new_status else 'blocked'
    return jsonify({'message': f'User {status_text} successfully', 'status': new_status})

@app.route('/api/user/<int:user_id>/delete', methods=['DELETE'])
def api_delete_user(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot delete your own account'}), 400

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    
    try:
        cursor.execute("SELECT id, role FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        if not user:
            return jsonify({'error': 'User not found'}), 404
        if user['role'] == 'head_admin':
            return jsonify({'error': 'Cannot delete a Head Admin here.'}), 403

        cursor.execute("DELETE FROM document_requests WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM event_permits WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM notifications WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM announcement_reads WHERE user_id = %s", (user_id,))
        
        cursor.execute("UPDATE admin_activity_logs SET admin_id = NULL WHERE admin_id = %s", (user_id,))
        cursor.execute("UPDATE announcements SET created_by = NULL WHERE created_by = %s", (user_id,))

        cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
        
        conn.commit()
        return jsonify({'message': 'User deleted successfully'})
        
    except Exception as e:
        conn.rollback()
        print(f"Delete error: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    finally:
        conn.close()

@app.route('/api/user/<int:user_id>/request-password-change', methods=['POST'])
def request_password_change(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
        
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT id, first_name, last_name, role FROM users WHERE id = %s", (user_id,))
        target_admin = cursor.fetchone()
        if not target_admin:
            return jsonify({'error': 'Admin not found'}), 404
            
        cursor.execute("SELECT email, first_name FROM users WHERE id = %s", (session['user_id'],))
        head_admin = cursor.fetchone()
        
        # Gumawa ng 6-digit code
        otp_code = f"{secrets.randbelow(1000000):06d}"
        
        # I-save sa session (naka-tie sa target user para hindi magamit sa iba)
        session['admin_pass_otp'] = otp_code
        session['admin_pass_target'] = user_id
        session['admin_pass_time'] = datetime.datetime.now().timestamp()
        
        subject = "Admin Password Change - Verification Code"
        body_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;background:#f4f8f5;">
            <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;text-align:center;">
                <h2 style="color:#0f3d2a;">🔐 Verification Code</h2>
                <p>Hello <strong>{esc(head_admin['first_name'])}</strong>,</p>
                <p>You requested to change the password for <strong>{esc(target_admin['first_name'])} {esc(target_admin['last_name'])}</strong> ({target_admin['role']}).</p>
                <p>Your 6-digit verification code is:</p>
                <h1 style="font-size:42px;letter-spacing:12px;font-family:'Courier New',monospace;color:#0f3d2a;background:#f4f8f5;padding:15px;border-radius:10px;">{otp_code}</h1>
                <p style="color:#64748b;font-size:13px;">This code expires in 10 minutes.</p>
            </div>
        </body></html>
        """
        send_email(head_admin['email'], subject, body_html)

        return jsonify({'success': True, 'message': 'Verification code sent to your email.'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@app.route('/api/user/confirm-password-change', methods=['POST'])
def confirm_password_change():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
        
    data = request.get_json()
    otp_code = data.get('otp_code', '')
    new_password = data.get('new_password', '')
    target_id = data.get('target_id')
    
    if not otp_code or not new_password or len(new_password) < 8:
        return jsonify({'error': 'Invalid input. Password must be at least 8 characters.'}), 400
        
    # I-check kung tugma ang OTP at hindi expired (10 mins = 600 seconds)
    saved_otp = session.get('admin_pass_otp')
    saved_target = session.get('admin_pass_target')
    saved_time = session.get('admin_pass_time', 0)
    
    current_time = datetime.datetime.now().timestamp()
    
    if str(target_id) != str(saved_target):
        return jsonify({'error': 'Target admin mismatch. Please try again.'}), 400
        
    if not saved_otp or saved_otp != otp_code:
        return jsonify({'error': 'Invalid verification code.'}), 400
        
    if current_time - saved_time > 600:
        return jsonify({'error': 'Verification code has expired. Please request a new one.'}), 400
        
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT id, first_name, last_name, email, role FROM users WHERE id = %s", (target_id,))
        target_admin = cursor.fetchone()
        if not target_admin:
            return jsonify({'error': 'Admin not found'}), 404
            
        hashed_password = generate_password_hash(new_password)
        cursor.execute("""
            UPDATE users SET password = %s, temp_password = FALSE,
                             password_version = password_version + 1
            WHERE id = %s
        """, (hashed_password, target_id))
        
        cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (session['user_id'], 'password_changed', None, f"Head Admin changed password for {target_admin['role']} (ID: {target_id})"))
        
        conn.commit()

        # ✅ SEND CONFIRMATION EMAIL SA TARGET ADMIN
        try:
            role_display = target_admin['role'].replace('admin_', '').replace('_', ' ').title()
            if target_admin['role'] == 'admin_documents':
                role_display = 'Documents Admin'
            elif target_admin['role'] == 'head_admin':
                role_display = 'Head Admin'

            subject = "Your Password Has Been Changed - Barangay Sto. Nino"
            body_html = f"""
            <!DOCTYPE html>
            <html><body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
                <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
                    <tr><td align="center">
                        <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                            <tr>
                                <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                                    <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">🔐</div>
                                    <h1 style="margin:0;color:#fff;font-size:22px;">Password Changed</h1>
                                </td>
                            </tr>
                            <tr>
                                <td style="padding:35px 40px;">
                                    <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">Hello, {esc(target_admin['first_name'])}!</h2>
                                    <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">
                                        Your password has been successfully changed by the <strong>Head Admin</strong> on <strong>{datetime.datetime.now().strftime('%B %d, %Y at %I:%M %p')}</strong>.
                                    </p>
                                    <table style="background:#f8fafc;border-left:4px solid #1a5d3a;padding:20px;border-radius:10px;margin:20px 0;width:100%;">
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Account:</strong> {esc(target_admin['first_name'])} {esc(target_admin['last_name'])}</td></tr>
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Role:</strong> {role_display}</td></tr>
                                        <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Email:</strong> {esc(target_admin['email'])}</td></tr>
                                    </table>
                                    <table style="background:#fef2f2;border-left:4px solid #ef4444;padding:15px;border-radius:10px;margin:20px 0;width:100%;">
                                        <tr><td style="color:#991b1b;font-size:13px;">
                                            ⚠️ <strong>If you did not request this change,</strong> please contact the Head Admin immediately.
                                        </td></tr>
                                    </table>
                                    <table width="100%" style="margin:25px 0 10px;"><tr><td align="center">
                                        <a href="{BASE_URL}/login" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a,#228b54);color:#fff;padding:14px 40px;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">Login Now</a>
                                    </td></tr></table>
                                </td>
                            </tr>
                            <tr><td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:20px;text-align:center;">
                                <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                            </td></tr>
                        </table>
                    </td></tr>
                </table>
            </body></html>
            """
            send_email(target_admin['email'], subject, body_html)
        except Exception as email_err:
            print(f"Confirmation email error: {email_err}")

        # ✅ CREATE NOTIFICATION SA TARGET ADMIN
        try:
            create_notification(
                target_id,
                '🔐 Password Changed',
                f'Your password has been changed by the Head Admin on {datetime.datetime.now().strftime("%B %d, %Y at %I:%M %p")}.',
                'password_changed',
                link='/'
            )
        except Exception as notif_err:
            print(f"Notification error: {notif_err}")
        
        # Clear session data
        session.pop('admin_pass_otp', None)
        session.pop('admin_pass_target', None)
        session.pop('admin_pass_time', None)

        return jsonify({'success': True, 'message': 'Password updated successfully'})
    except Exception as e:
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/user/<int:user_id>/toggle-active', methods=['POST'])
def api_toggle_admin_active(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot deactivate your own account'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role, is_verified FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'Admin not found'}), 404
    if user['role'] == 'head_admin':
        conn.close()
        return jsonify({'error': 'Cannot deactivate another Head Admin'}), 400
    new_status = not user['is_verified']
    cursor.execute("UPDATE users SET is_verified = %s WHERE id = %s", (new_status, user_id))
    conn.commit()
    conn.close()
    status_text = 'activated' if new_status else 'deactivated'
    return jsonify({'success': True, 'message': f'Admin {status_text} successfully', 'status': new_status})

@app.route('/api/user/<int:user_id>/delete-admin', methods=['DELETE'])
def api_delete_admin(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot delete your own account'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role, email FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'Admin not found'}), 404
    if user['role'] == 'head_admin':
        conn.close()
        return jsonify({'error': 'Cannot delete another Head Admin'}), 400
    try:
        cursor.execute("UPDATE admin_activity_logs SET admin_id = NULL WHERE admin_id = %s", (user_id,))
        cursor.execute("UPDATE announcements SET created_by = NULL WHERE created_by = %s", (user_id,))
        cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': 'Admin deleted successfully'})
    except mysql.connector.Error as e:
        conn.rollback()
        conn.close()
        return jsonify({'error': f'Database error: {str(e)}'}), 500

@app.route('/admins')
def admin_management():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Please login as Head Admin.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT id, first_name, last_name, email, contact_number, address, role, is_verified, created_at
        FROM users
        WHERE role IN ('head_admin', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4', 'admin_documents')
        ORDER BY role DESC, created_at ASC
    """)
    admins = cursor.fetchall()
    conn.close()
    for admin in admins:
        if admin.get('created_at') and hasattr(admin['created_at'], 'strftime'):
            admin['created_at'] = admin['created_at'].strftime('%b %d, %Y')
    return render_template('admin/admin_management.html', admins=admins)

@app.route('/api/residents')
def api_get_residents():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, first_name, last_name, email FROM users WHERE role = 'resident' ORDER BY first_name ASC")
    residents = cursor.fetchall()
    conn.close()
    return jsonify(residents)

@app.route('/create-admin', methods=['POST'])
def create_admin():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
        
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()
    email = request.form.get('email', '').strip()
    role = request.form.get('role', 'admin_court_1')

    if not first_name or not last_name or not email:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('admin_management'))
    if role not in ADMIN_ROLES:
        flash('Invalid role selected.', 'danger')
        return redirect(url_for('admin_management'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
    existing = cursor.fetchone()
    if existing:
        conn.close()
        flash('Email address already registered.', 'danger')
        return redirect(url_for('admin_management'))

    import secrets
    temp_password = secrets.token_urlsafe(16)
    hashed_password = generate_password_hash(temp_password)
    
    cursor.execute("""
        INSERT INTO users (first_name, last_name, email, password, role, is_verified, temp_password)
        VALUES (%s, %s, %s, %s, %s, TRUE, TRUE)
    """, (first_name, last_name, email, hashed_password, role))
    new_user_id = cursor.lastrowid
    conn.commit()
    
    setup_token = secrets.token_urlsafe(32)
    expires_at = datetime.datetime.now() + datetime.timedelta(hours=72)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auto_login_tokens (
            id INT PRIMARY KEY AUTO_INCREMENT,
            user_id INT NOT NULL,
            token VARCHAR(255) NOT NULL UNIQUE,
            expires_at DATETIME NOT NULL,
            used BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    conn.commit()

    cursor.execute("""
        INSERT INTO auto_login_tokens (user_id, token, expires_at) VALUES (%s, %s, %s)
    """, (new_user_id, setup_token, expires_at))
    conn.commit()
    conn.close()
    
    subject = "Welcome to Barangay Sto. Nino Admin Panel"
    role_display = role.replace('admin_', '').replace('_', ' ').title()
    if role == 'head_admin': role_display = 'Head Admin'
    elif role == 'admin_documents': role_display = 'Documents Admin'

    body_html = f"""
    <!DOCTYPE html>
    <html><body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
            <tr><td align="center">
                <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                    <tr>
                        <td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                            <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">🛡️</div>
                            <h1 style="margin:0;color:#fff;font-size:22px;">Welcome to the Admin Team!</h1>
                        </td>
                    </tr>
                    <tr>
                        <td style="padding:35px 40px;">
                            <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">Hello, {esc(first_name)}!</h2>
                            <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">
                                Your admin account has been successfully created. You can now access the dashboard using the button below.
                            </p>
                            <table style="background:#f8fafc;border-left:4px solid #1a5d3a;padding:20px;border-radius:10px;margin:20px 0;width:100%;">
                                <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Role:</strong> <span style="color:#1a5d3a;">{role_display}</span></td></tr>
                                <tr><td style="padding:6px 0;color:#334155;font-size:14px;"><strong>Email:</strong> {esc(email)}</td></tr>
                            </table>
                            
                            <div style="background:#fffbeb;border-left:4px solid #f59e0b;padding:15px;border-radius:10px;margin:20px 0;">
                                <p style="margin:0;color:#92400e;font-size:13px;line-height:1.6;">
                                   🔐 <strong>Action required:</strong> Please click the button below to set your password. The link expires in 72 hours and can be used only once.
                            </div>
                            
                            <table width="100%" style="margin:25px 0 10px;"><tr><td align="center">
                                <a href="{BASE_URL}/set-password/{setup_token}" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a,#228b54);color:#fff;padding:14px 40px;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">Set Your Password</a>
                            </td></tr></table>
                            
                            <p style="margin:20px 0 0;color:#94a3b8;font-size:12px;text-align:center;">
                            This link expires in 72 hours and can be used only once.
                            </p>

                            <p style="margin:15px 0 0;color:#64748b;font-size:12px;text-align:center;word-break:break-all;">
                                If the button doesn't work, copy and paste this into your browser:<br>
                                {BASE_URL}/set-password/{setup_token}
                            </p>
                        </td>
                    </tr>
                </table>
            </td></tr>
        </table>
    </body></html>
    """
    send_email(email, subject, body_html)

    flash(f'Admin created successfully! A password-setup link has been emailed to {email}.', 'success')
    return redirect(url_for('admin_management'))

@app.route('/api/user/<int:user_id>/update-role', methods=['POST'])
def api_update_user_role(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot change your own role'}), 400
    data = request.get_json(silent=True) or {}
    new_role = data.get('role')
    if new_role not in ADMIN_ROLES:
        return jsonify({'error': 'Invalid role'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'User not found'}), 404
    if user['role'] not in ADMIN_ROLES:
        conn.close()
        return jsonify({'error': 'Resident accounts cannot be promoted.'}), 403
    if user['role'] == 'head_admin':
        conn.close()
        return jsonify({'error': 'Cannot change Head Admin role.'}), 403
    cursor.execute("UPDATE users SET role = %s WHERE id = %s", (new_role, user_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Admin role updated successfully'})

@app.route('/api/user/<int:user_id>/promote', methods=['POST'])
def api_promote_admin(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot change your own role'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'User not found'}), 404
    if user['role'] == 'resident':
        conn.close()
        return jsonify({'error': 'Resident accounts cannot be promoted to Admin.'}), 403
    if user['role'] in ADMIN_ROLES:
        conn.close()
        return jsonify({'error': 'User is already an admin'}), 400
    conn.close()
    return jsonify({'error': 'Invalid account role'}), 400

@app.route('/api/user/<int:user_id>/demote', methods=['POST'])
def api_demote_admin(user_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    if user_id == session['user_id']:
        return jsonify({'error': 'You cannot demote yourself'}), 400
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, role FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'User not found'}), 404
    if user['role'] == 'head_admin':
        conn.close()
        return jsonify({'error': 'Cannot demote Head Admin'}), 403
    if user['role'] in ADMIN_ROLES:
        conn.close()
        return jsonify({'error': 'Admin accounts cannot be demoted to Resident.'}), 403
    conn.close()
    return jsonify({'error': 'User is not an admin'}), 400

# ============================================================
# ANNOUNCEMENTS
# ============================================================
@app.route('/announcements')
def announcements():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Please login as Head Admin.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT a.*, u.first_name, u.last_name
        FROM announcements a
        LEFT JOIN users u ON a.created_by = u.id
        ORDER BY a.is_pinned DESC, a.created_at DESC
    """)
    announcements = cursor.fetchall()

    cursor.execute("SELECT COUNT(*) as total FROM announcements")
    total_announcements = cursor.fetchone()['total']
    cursor.execute("""
        SELECT COUNT(*) as total FROM announcements
        WHERE MONTH(created_at) = MONTH(CURRENT_DATE()) AND YEAR(created_at) = YEAR(CURRENT_DATE())
    """)
    this_month = cursor.fetchone()['total']
    cursor.execute("""
        SELECT COUNT(*) as total FROM announcements
        WHERE YEARWEEK(created_at, 1) = YEARWEEK(CURRENT_DATE(), 1)
    """)
    this_week = cursor.fetchone()['total']
    conn.close()

    return render_template('admin/announcements.html',
                         announcements=announcements,
                         total_announcements=total_announcements,
                         this_month=this_month,
                         this_week=this_week)

@app.route('/create-announcement', methods=['POST'])
def create_announcement():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    title = request.form.get('title', '').strip()
    content = request.form.get('content', '').strip()
    is_draft = request.form.get('is_draft', '0') == '1'
    
    image_file = None
    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename:
            image_file = save_uploaded_file(file)

    if not title or not content:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('announcements'))
        
    conn = get_db()
    cursor = conn.cursor()
    # Kailangan mo munang mag-ADD COLUMN image_path VARCHAR(255) NULL sa announcements table mo sa MySQL!
    cursor.execute("""
        INSERT INTO announcements (title, content, created_by, is_draft, image_path)
        VALUES (%s, %s, %s, %s, %s)
    """, (title, content, session['user_id'], is_draft, image_file))
    conn.commit()
    conn.close()
    
    if is_draft:
        flash('Announcement saved as draft!', 'info')
    else:
        flash('Announcement posted successfully!', 'success')
    return redirect(url_for('announcements'))


@app.route('/edit-announcement/<int:announcement_id>', methods=['POST'])
def edit_announcement(announcement_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    title = request.form.get('title', '').strip()
    content = request.form.get('content', '').strip()
    
    if not title or not content:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('announcements'))
        
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    
    # Kunin muna kung may existing image
    cursor.execute("SELECT image_path FROM announcements WHERE id = %s", (announcement_id,))
    ann = cursor.fetchone()
    image_file = ann['image_path'] if ann else None
    
    # Kung may bagong upload, palitan
    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename:
            image_file = save_uploaded_file(file)
            
    cursor.execute("""
        UPDATE announcements SET title = %s, content = %s, image_path = %s WHERE id = %s
    """, (title, content, image_file, announcement_id))
    conn.commit()
    conn.close()
    flash('Announcement updated successfully!', 'success')
    return redirect(url_for('announcements'))

@app.route('/delete-announcement/<int:announcement_id>', methods=['DELETE'])
def delete_announcement(announcement_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM announcements WHERE id = %s", (announcement_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': 'Announcement deleted successfully'})

@app.route('/api/announcement/<int:announcement_id>/view', methods=['POST'])
def increment_announcement_view(announcement_id):
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE announcements SET view_count = COALESCE(view_count, 0) + 1 WHERE id = %s
        """, (announcement_id,))
        conn.commit()
        cursor.execute("SELECT view_count FROM announcements WHERE id = %s", (announcement_id,))
        result = cursor.fetchone()
        conn.close()
        return jsonify({'success': True, 'view_count': result[0] if result else 0})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/announcement/<int:announcement_id>/toggle-pin', methods=['POST'])
def toggle_announcement_pin(announcement_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, is_pinned, title FROM announcements WHERE id = %s", (announcement_id,))
    ann = cursor.fetchone()
    if not ann:
        conn.close()
        return jsonify({'error': 'Announcement not found'}), 404
    new_status = not ann['is_pinned']
    cursor.execute("UPDATE announcements SET is_pinned = %s WHERE id = %s", (new_status, announcement_id))
    conn.commit()
    conn.close()
    status_text = 'pinned' if new_status else 'unpinned'
    return jsonify({'success': True, 'message': f'Announcement {status_text} successfully', 'is_pinned': new_status})

@app.route('/api/announcement/<int:announcement_id>/toggle-draft', methods=['POST'])
def toggle_announcement_draft(announcement_id):
    if 'user_id' not in session or session.get('role') != 'head_admin':
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, is_draft FROM announcements WHERE id = %s", (announcement_id,))
    ann = cursor.fetchone()
    if not ann:
        conn.close()
        return jsonify({'error': 'Announcement not found'}), 404
    new_status = not ann['is_draft']
    cursor.execute("UPDATE announcements SET is_draft = %s WHERE id = %s", (new_status, announcement_id))
    conn.commit()
    conn.close()
    status_text = 'saved as draft' if new_status else 'published'
    return jsonify({'success': True, 'message': f'Announcement {status_text} successfully', 'is_draft': new_status})

@app.route('/api/announcement/<int:announcement_id>/mark-read', methods=['POST'])
def mark_announcement_read(announcement_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        user_id = session['user_id']
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id FROM announcements WHERE id = %s", (announcement_id,))
        if not cursor.fetchone():
            conn.close()
            return jsonify({'error': 'Announcement not found'}), 404
        cursor.execute("""
            INSERT IGNORE INTO announcement_reads (user_id, announcement_id) VALUES (%s, %s)
        """, (user_id, announcement_id))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': 'Marked as read'})
    except Exception as e:
        print(f"Error marking as read: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/announcements/mark-all-read', methods=['POST'])
def mark_all_announcements_read():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        user_id = session['user_id']
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT IGNORE INTO announcement_reads (user_id, announcement_id)
            SELECT %s, id FROM announcements WHERE is_draft = FALSE
        """, (user_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': 'All marked as read'})
    except Exception as e:
        print(f"Error marking all as read: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/announcements')
def admin_view_announcements():
    if 'user_id' not in session:
        flash('Please login first.', 'warning')
        return redirect(url_for('login'))
    allowed_roles = ['head_admin', 'admin_documents', 'admin_court_1', 'admin_court_2', 'admin_court_3', 'admin_court_4']
    if session.get('role') not in allowed_roles:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT a.*, u.first_name, u.last_name
        FROM announcements a
        LEFT JOIN users u ON a.created_by = u.id
        WHERE a.is_draft = FALSE
        ORDER BY a.is_pinned DESC, a.created_at DESC
    """)
    announcements = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) as total FROM announcements WHERE is_draft = FALSE")
    total_announcements = cursor.fetchone()['total']
    cursor.execute("SELECT COUNT(*) as total FROM announcements WHERE is_draft = FALSE AND is_pinned = TRUE")
    pinned_count = cursor.fetchone()['total']
    conn.close()
    return render_template('admin/admin_view_announcements.html',
                         announcements=announcements,
                         total_announcements=total_announcements,
                         pinned_count=pinned_count)

@app.route('/user-announcements')
@role_required('resident')
def user_announcements():
    if 'user_id' not in session:
        flash('Please login first.', 'warning')
        return redirect(url_for('login'))
    user_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT a.*, u.first_name, u.last_name,
               CASE WHEN ar.id IS NOT NULL THEN 1 ELSE 0 END as is_read
        FROM announcements a
        LEFT JOIN users u ON a.created_by = u.id
        LEFT JOIN announcement_reads ar ON ar.announcement_id = a.id AND ar.user_id = %s
        WHERE a.is_draft = FALSE
        ORDER BY a.is_pinned DESC, a.created_at DESC
    """, (user_id,))
    announcements = cursor.fetchall()
    conn.close()
    notifications = announcements[:5]
    return render_template('user_announcements.html', announcements=announcements, notifications=notifications)

@app.route('/api/announcements/unread_count', methods=['GET'])
def api_unread_announcements_count():
    if 'user_id' not in session:
        return jsonify({'unread_count': 0})
    try:
        user_id = session['user_id']
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT COUNT(*) as unread_count
            FROM announcements a
            LEFT JOIN announcement_reads ar ON ar.announcement_id = a.id AND ar.user_id = %s
            WHERE a.is_draft = FALSE AND ar.id IS NULL
        """, (user_id,))
        result = cursor.fetchone()
        unread = result['unread_count'] if result else 0
        conn.close()
        return jsonify({'unread_count': unread})
    except Exception as e:
        print(f"Error fetching unread count: {e}")
        return jsonify({'unread_count': 0})

@app.route('/api/announcements/recent', methods=['GET'])
def api_recent_announcements():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized', 'announcements': []}), 401
    try:
        limit = int(request.args.get('limit', 5))
        if limit > 20: limit = 20
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        user_id = session['user_id']
        
        # SIGURADUHING KASAMA ANG image_path
        cursor.execute("""
            SELECT a.id, a.title, a.content, a.created_at, a.image_path,
                   CASE WHEN ar.id IS NOT NULL THEN 1 ELSE 0 END as is_read
            FROM announcements a
            LEFT JOIN announcement_reads ar ON ar.announcement_id = a.id AND ar.user_id = %s
            WHERE a.is_draft = FALSE
            ORDER BY a.is_pinned DESC, a.created_at DESC
            LIMIT %s
        """, (user_id, limit))
        announcements = cursor.fetchall()
        conn.close()
        for a in announcements:
            if a.get('created_at') and hasattr(a['created_at'], 'strftime'):
                a['created_at'] = a['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        return jsonify({'success': True, 'announcements': announcements})
    except Exception as e:
        print(f"Recent announcements error: {e}")
        return jsonify({'error': str(e), 'announcements': []}), 500
    
@app.route('/send-email-all', methods=['POST'])
def send_email_all():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    subject = request.form.get('subject', '').strip()
    message = request.form.get('message', '').strip()
    if not subject or not message:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('announcements'))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT email, first_name FROM users WHERE role = 'resident'")
    users = cursor.fetchall()
    conn.close()
    if not users:
        flash('Walang residents na pwedeng padalhan.', 'warning')
        return redirect(url_for('announcements'))
    body_template = """
    <html><body style="margin:0;padding:0;background:#f4f8f5;font-family:'Segoe UI',Tahoma,sans-serif;">
        <table width="100%" style="background:#f4f8f5;padding:40px 15px;">
            <tr><td align="center">
                <table width="600" style="max-width:600px;background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.08);">
                    <tr><td style="background:linear-gradient(135deg,#0f3d2a,#228b54);padding:35px;text-align:center;">
                        <div style="width:70px;height:70px;background:#fff;border-radius:50%;line-height:70px;font-size:32px;margin:0 auto 12px;">📢</div>
                        <h1 style="margin:0;color:#fff;font-size:22px;">Barangay Announcement</h1>
                    </td></tr>
                    <tr><td style="padding:35px 40px;">
                        <h2 style="margin:0 0 15px;color:#0f3d2a;font-size:20px;">__SUBJECT__</h2>
                        <p style="margin:0 0 20px;color:#64748b;font-size:14px;line-height:1.7;">__MESSAGE__</p>
                        <table width="100%" style="margin:25px 0 10px;"><tr><td align="center">
                            <a href="__BASE_URL__/login" style="display:inline-block;background:linear-gradient(135deg,#0f3d2a,#228b54);color:#fff;padding:14px 40px;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">Login to Portal</a>
                        </td></tr></table>
                    </td></tr>
                    <tr><td style="background:#0f3d2a;padding:20px;text-align:center;">
                        <p style="margin:0;color:#c9d6f0;font-size:11px;">© 2026 Barangay Sto. Nino. Automated message.</p>
                    </td></tr>
                </table>
            </td></tr>
        </table>
    </body></html>
    """
    sent_count = 0
    failed_count = 0
    for user in users:
        body_html = (body_template.replace('__SUBJECT__', esc(subject))
                                   .replace('__MESSAGE__', esc(message).replace('\n', '<br>'))
                                   .replace('__BASE_URL__', BASE_URL))
        if send_email(user['email'], subject, body_html):
            sent_count += 1
        else:
            failed_count += 1
    if failed_count > 0:
        flash(f'Email sent to {sent_count} users. {failed_count} failed.', 'warning')
    else:
        flash(f'Email sent to {sent_count} users successfully!', 'success')
    return redirect(url_for('announcements'))

@app.route('/api/permits', methods=['GET', 'POST'])
@role_required('resident')
def api_permits():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    if request.method == 'GET':
        cursor.execute("SELECT * FROM event_permits WHERE user_id = %s ORDER BY requested_at DESC", (session['user_id'],))
        permits = cursor.fetchall()
        conn.close()
        return jsonify(permits)

    if request.method == 'POST':
        data = request.json
        event_name = data.get('event_name', '').strip()
        event_date = data.get('event_date', '').strip()
        start_time = data.get('start_time', '').strip()[:5]
        end_time = data.get('end_time', '').strip()[:5]
        venue = data.get('venue', '').strip()
        if not event_name or not event_date or not start_time or not end_time or not venue:
            conn.close()
            return jsonify({'error': 'Please fill in all required fields.'}), 400
        cursor.execute("""
            SELECT id FROM event_permits
            WHERE venue = %s AND event_date = %s AND status = 'approved'
              AND start_time < %s AND end_time > %s LIMIT 1
        """, (venue, event_date, end_time, start_time))
        if cursor.fetchone():
            conn.close()
            return jsonify({'error': 'This time slot is already taken by an approved event at this venue.'}), 409
        ref_num = f"BP-{datetime.datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"
        queue_num = get_next_queue_number('event_permits', venue)
        cursor.execute("""
            INSERT INTO event_permits (
                user_id, event_name, event_description, purpose, event_date,
                start_time, end_time, estimated_attendees, venue,
                status, requirements_file, reference_number, queuing_number
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s)
        """, (
            session['user_id'], event_name, data.get('event_description', ''),
            data.get('purpose', ''), event_date, start_time, end_time,
            data.get('estimated_attendees', 0), venue, data.get('requirement', None),
            ref_num, queue_num
        ))
        conn.commit()
        permit_id = cursor.lastrowid
        create_notification(
            session['user_id'],
            '🎉 Permit Application Submitted',
            f'Your event permit "{event_name}" has been submitted for review. Reference: {ref_num} | Queue: {queue_num}',
            'permit_submitted',
            link='/my-requests'
        )
        conn.close()
        return jsonify({
            'message': 'Permit submitted successfully',
            'id': permit_id,
            'reference_number': ref_num,
            'queuing_number': queue_num
        }), 201

@app.route('/api/permits/notifications', methods=['GET'])
def api_notifications():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT * FROM notifications WHERE user_id = %s ORDER BY created_at DESC LIMIT 50
    """, (session['user_id'],))
    notifications = cursor.fetchall()
    conn.close()
    return jsonify(notifications)

@app.route('/api/permits/notifications/unread_count', methods=['GET'])
def api_unread_count():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT COUNT(*) as unread_count FROM notifications WHERE user_id = %s AND is_read = FALSE", (session['user_id'],))
    result = cursor.fetchone()
    conn.close()
    return jsonify({'unread_count': result['unread_count']})

@app.route('/api/permits/notifications/<int:notif_id>/mark_read', methods=['POST'])
def api_mark_read(notif_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE notifications SET is_read = TRUE WHERE id = %s AND user_id = %s", (notif_id, session['user_id']))
    conn.commit()
    conn.close()
    return jsonify({'message': 'Marked as read'})

@app.route('/api/permits/notifications/mark_all_read', methods=['POST'])
def api_mark_all_read():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE notifications SET is_read = TRUE WHERE user_id = %s", (session['user_id'],))
    conn.commit()
    conn.close()
    return jsonify({'message': 'All notifications marked as read'})

@app.route('/api/document-requests')
def api_document_requests():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM document_requests WHERE user_id = %s ORDER BY created_at DESC", (session['user_id'],))
    requests = cursor.fetchall()
    conn.close()
    return jsonify(requests)

# ============================================================
# SETTINGS (DUAL PURPOSE: HEAD ADMIN + RESIDENT)
# ============================================================
@app.route('/settings')
def settings():
    if 'user_id' not in session:
        flash('Please login first.', 'warning')
        return redirect(url_for('login'))
    role = session.get('role')
    if role == 'head_admin':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS system_config (
                id INT PRIMARY KEY AUTO_INCREMENT,
                barangay_name VARCHAR(255),
                barangay_address VARCHAR(255),
                contact_number VARCHAR(50),
                email_notifications VARCHAR(20) DEFAULT 'enabled',
                maintenance_mode BOOLEAN DEFAULT FALSE,
                maintenance_message TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        cursor.execute("SELECT * FROM system_config LIMIT 1")
        config = cursor.fetchone()
        if not config:
            cursor.execute("""
                INSERT INTO system_config (barangay_name, barangay_address, contact_number, email_notifications, maintenance_mode)
                VALUES ('Barangay Sto. Nino', 'Paranaque City', 'N/A', 'enabled', FALSE)
            """)
            conn.commit()
            cursor.execute("SELECT * FROM system_config LIMIT 1")
            config = cursor.fetchone()
        conn.close()
        maintenance_mode = config.get('maintenance_mode', False) if config else False
        return render_template('admin/settings.html', config=config, maintenance_mode=maintenance_mode)

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()
    conn.close()
    return render_template('settings.html', user=user)

@app.route('/update-profile', methods=['POST'])
def update_profile():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
        
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()
    email = request.form.get('email', '').strip() # Kukunin pa rin natin para sa validation kung meron man
    
    if not first_name or not last_name:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('settings'))
        
    conn = get_db()
    cursor = conn.cursor()
    
    # HINDI NA ISASAMA ANG EMAIL SA UPDATE
    cursor.execute("UPDATE users SET first_name = %s, last_name = %s WHERE id = %s",
                   (first_name, last_name, session['user_id']))
    conn.commit()
    conn.close()
    
    session['fullname'] = f"{first_name} {last_name}"
    # Hindi na natin gagalawin ang session['email'] dahil hindi naman nagbago
    
    flash('Profile updated successfully!', 'success')
    return redirect(url_for('settings'))

@app.route('/change-password', methods=['POST'])
@limiter.limit("5 per minute")
def change_password():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
        
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    otp_code = request.form.get('otp_code', '').strip()
    
    # ✅ Basic validation
    if not current_password or not new_password or not confirm_password or not otp_code:
        flash('Please fill in all fields including the verification code.', 'danger')
        return redirect(url_for('settings'))
    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('settings'))
    if len(new_password) < 8:
        flash('New password must be at least 8 characters.', 'danger')
        return redirect(url_for('settings'))
        
    # === ✅ OTP VALIDATION (STRICT — HINDI PWEDENG LUMUSOT) ===
    saved_otp = session.get('settings_otp_code')
    saved_time = session.get('settings_otp_time', 0)
    
    # 1. Dapat may OTP
    if not saved_otp:
        flash('No OTP requested. Please click "Send Code" first.', 'danger')
        return redirect(url_for('settings'))
    
    # 2. Dapat hindi expired (5 mins)
    if datetime.datetime.now().timestamp() - saved_time > 300:
        session.pop('settings_otp_code', None)
        session.pop('settings_otp_time', None)
        session.pop('settings_otp_attempts', None)
        session.modified = True
        flash('Verification code has expired. Please request a new one.', 'danger')
        return redirect(url_for('settings'))
    
    # 3. Dapat TAMA ang OTP (case-sensitive, exact match)
    attempts = session.get('settings_otp_attempts', 0)
    if attempts >= 5:
        session.pop('settings_otp_code', None)
        session.pop('settings_otp_time', None)
        session.pop('settings_otp_attempts', None)
        session.modified = True
        flash('Too many failed attempts. Please request a new code.', 'danger')
        return redirect(url_for('settings'))
    if not secrets.compare_digest(str(saved_otp).strip().encode(), str(otp_code).strip().encode()):
        session['settings_otp_attempts'] = attempts + 1
        session.modified = True
        flash('Invalid verification code. Please try again.', 'danger')
        return redirect(url_for('settings'))
        
    # === UPDATE PASSWORD ===
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT password FROM users WHERE id = %s", (session['user_id'],))
        user = cursor.fetchone()
        
        if not user or not safe_check_password(user['password'], current_password):
            flash('Current password is incorrect.', 'danger')
            return redirect(url_for('settings'))
            
        hashed_password = generate_password_hash(new_password)
        cursor.execute("""
            UPDATE users SET password = %s, temp_password = FALSE,
                             password_version = password_version + 1
            WHERE id = %s
        """, (hashed_password, session['user_id']))
        conn.commit()
        # ✅ I-update ang session para hindi ma-force logout ang sarili
        cursor.execute("SELECT password_version FROM users WHERE id = %s", (session['user_id'],))
        new_version = cursor.fetchone()
        if new_version:
            session['password_version'] = new_version.get('password_version', 0)
            session.modified = True
    finally:
        conn.close()

    # ✅ Burahin ang OTP para hindi na magamit muli
    session.pop('settings_otp_code', None)
    session.pop('settings_otp_time', None)
    session.pop('settings_otp_attempts', None)
    session.pop('password_otp_verified', None)
    session.pop('password_otp_verified_at', None)
    session['temp_password'] = False
    session.modified = True
    
    flash('Password changed successfully!', 'success')
    return redirect(url_for('settings'))

@app.route('/system-config', methods=['POST'])
def system_config():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    barangay_name = request.form.get('barangay_name', '').strip()
    barangay_address = request.form.get('barangay_address', '').strip()
    contact_number = request.form.get('contact_number', '').strip()
    email_notifications = request.form.get('email_notifications', 'enabled')
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM system_config LIMIT 1")
    config_exists = cursor.fetchone()
    if config_exists:
        cursor.execute("""
            UPDATE system_config SET barangay_name = %s, barangay_address = %s, contact_number = %s, email_notifications = %s
            WHERE id = 1
        """, (barangay_name, barangay_address, contact_number, email_notifications))
    else:
        cursor.execute("""
            INSERT INTO system_config (barangay_name, barangay_address, contact_number, email_notifications)
            VALUES (%s, %s, %s, %s)
        """, (barangay_name, barangay_address, contact_number, email_notifications))
    conn.commit()
    conn.close()
    flash('System configuration updated successfully!', 'success')
    return redirect(url_for('settings'))

@app.route('/toggle-maintenance', methods=['POST'])
def toggle_maintenance():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))
    maintenance_message = request.form.get('maintenance_message', 'System is currently under maintenance. Please check back later.')
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT maintenance_mode FROM system_config WHERE id = 1")
    config = cursor.fetchone()
    if config:
        new_mode = not config['maintenance_mode']
        cursor.execute("""
            UPDATE system_config SET maintenance_mode = %s, maintenance_message = %s WHERE id = 1
        """, (new_mode, maintenance_message))
    else:
        new_mode = True
        cursor.execute("""
            INSERT INTO system_config (maintenance_mode, maintenance_message) VALUES (TRUE, %s)
        """, (maintenance_message,))
    conn.commit()
    conn.close()
    status = 'ON' if new_mode else 'OFF'
    flash(f'Maintenance mode turned {status}!', 'success')
    return redirect(url_for('settings'))



@app.route('/logout')
def logout():
    if 'user_id' in session:
        try:
            log_conn = get_db()
            log_cursor = log_conn.cursor()
            log_cursor.execute("""
                INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
                VALUES (%s, %s, %s, %s)
            """, (session['user_id'], 'logout', None, f'{session.get("role", "user")} logged out from {request.remote_addr}'))
            log_conn.commit()
            log_conn.close()
        except Exception as e:
            print(f"Logout log error: {e}")
    
    # BAGONG DAGDAG: Linisin lahat ng session keys
    session.clear()
    session.modified = True
    
    # BAGONG DAGDAG: no-cache header sa logout redirect
    response = redirect(url_for('login'))
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response
# ============================================================
# FORGOT PASSWORD ROUTES
# ============================================================
@app.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    if request.method == 'GET':
        return render_template('forgot_password.html')
    # Kukunin natin ang Email at New Password mula sa Page 1
    email = request.form.get('email', '').strip()
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    # 1. Validation
    if not email or not new_password or not confirm_password:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('forgot_password'))

    if new_password != confirm_password:
        flash('Passwords do not match.', 'danger')
        return redirect(url_for('forgot_password'))

    if len(new_password) < 8:
        flash('Password must be at least 8 characters long.', 'danger')
        return redirect(url_for('forgot_password'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, first_name, email, role FROM users WHERE email = %s", (email,))
    user = cursor.fetchone()
    
    # Secondary admins cannot reset by email code: only the Head Admin can set their password.
    # Same generic message so this does not reveal which emails are admins.
    if not user or user.get('role') in SECONDARY_ADMIN_ROLES:
        conn.close()
        flash('If that email is registered, a reset code has been sent. Please check your inbox.', 'info')
        return redirect(url_for('forgot_password'))

    # 2. Generate Code
    reset_code = f"{secrets.randbelow(1000000):06d}"
    expires_at = datetime.datetime.now() + datetime.timedelta(minutes=15)

    # 3. Save Code sa Database
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS password_resets (
            id INT PRIMARY KEY AUTO_INCREMENT,
            user_id INT NOT NULL,
            code VARCHAR(6) NOT NULL,
            expires_at DATETIME NOT NULL,
            used BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    conn.commit()

    cursor.execute(
        "SELECT COUNT(*) AS c FROM password_resets WHERE user_id = %s AND created_at > (NOW() - INTERVAL 1 HOUR)",
        (user['id'],))
    if (cursor.fetchone()['c'] or 0) >= 5:
        conn.close()
        flash('If that email is registered, a reset code has been sent. Please check your inbox.', 'info')
        return redirect(url_for('forgot_password'))

    cursor.execute("UPDATE password_resets SET used = TRUE WHERE user_id = %s AND used = FALSE", (user['id'],))
    cursor.execute("""
        INSERT INTO password_resets (user_id, code, expires_at) VALUES (%s, %s, %s)
    """, (user['id'], reset_code, expires_at))
    conn.commit()
    conn.close()

    # === IMPORTANTE: I-SAVE SA SESSION ===
    session['reset_email'] = user['email']
    session['reset_new_password'] = generate_password_hash(new_password)
    session['reset_attempts'] = 0
    session['reset_user_id'] = user['id']
    # =====================================

    # 4. Send Email
    subject = "Your Password Reset Code - Barangay Sto. Nino"
    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <h2>Password Reset Code</h2>
        <p>Hello {esc(user['first_name'])},</p>
        <p>Your reset code is:</p>
        <h1 style="font-size:42px;letter-spacing:12px;font-family:'Courier New',monospace;color:#0f3d2a;">{reset_code}</h1>
        <p>This code expires in 15 minutes.</p>
    </body></html>
    """
    send_email(user['email'], subject, body_html)
    
    flash('A 6-digit reset code has been sent to your email. Check your inbox.', 'info')
    return redirect(url_for('show_reset_page'))

# ============================================================
# ADMIN: REQUEST PASSWORD CHANGE FROM LOGIN PAGE (not logged in)
# Only the Head Admin can set a new password for secondary admins.
# ============================================================
SECONDARY_ADMIN_ROLES = ['admin_documents', 'admin_court_1', 'admin_court_2',
                         'admin_court_3', 'admin_court_4']
_ADMIN_EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]{2,}$')

@app.route('/admin/request-password-change', methods=['POST'])
@limiter.limit("5 per hour")
def admin_request_password_change():
    tag = '[ADMIN-PW-REQUEST]'
    reasons = []
    def dbg(msg):
        print(msg)
        reasons.append(msg.replace(tag, '').strip())
    generic_msg = 'If that admin account exists, your request was sent to the Head Admin.'
    email = request.form.get('email', '').strip().lower()
    dbg(f"{tag} received request for: {email!r}")

    if not _ADMIN_EMAIL_RE.match(email) or len(email) > 254:
        dbg(f"{tag} STOP: invalid email format")
        flash('Enter a valid admin email.', 'danger')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        # 1. Find the requesting admin
        cursor.execute("SELECT id, first_name, last_name, email, role FROM users WHERE LOWER(email) = %s", (email,))
        requester = cursor.fetchone()

        if not requester:
            dbg(f"{tag} STOP: no user with that email")
        elif requester['role'] not in SECONDARY_ADMIN_ROLES:
            dbg(f"{tag} STOP: user found but role is {requester['role']!r}, "
                  f"not a secondary admin ({SECONDARY_ADMIN_ROLES})")
        else:
            dbg(f"{tag} requester OK: id={requester['id']} role={requester['role']}")

            # 2. One request per hour per admin
            cursor.execute("""
                SELECT COUNT(*) AS c FROM admin_activity_logs
                WHERE admin_id = %s AND action = 'password_change_request'
                  AND created_at > (NOW() - INTERVAL 1 HOUR)
            """, (requester['id'],))
            recent = (cursor.fetchone() or {}).get('c', 0) or 0

            if recent > 0:
                dbg(f"{tag} STOP: this admin already requested {recent}x within the last hour (anti-spam)")
            else:
                role_display = {
                    'admin_documents': 'Documents Admin',
                    'admin_court_1': 'Court 1 Admin',
                    'admin_court_2': 'Court 2 Admin',
                    'admin_court_3': 'Court 3 Admin',
                    'admin_court_4': 'Court 4 Admin',
                }.get(requester['role'], 'Admin')
                full_name = f"{requester['first_name']} {requester['last_name']}"

                # 3. Find Head Admins
                cursor.execute("SELECT id, first_name, email FROM users WHERE role = 'head_admin'")
                head_admins = cursor.fetchall()
                dbg(f"{tag} head admins found: {[h['email'] for h in head_admins]}")
                if not head_admins:
                    dbg(f"{tag} STOP: no user has role 'head_admin', so nobody to email")

                # 4. Activity log (own try, so a log problem never blocks the email)
                try:
                    cursor.execute("""
                        INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
                        VALUES (%s, %s, %s, %s)
                    """, (requester['id'], 'password_change_request', None,
                          f'{role_display} requested a password change from the login page.'))
                    conn.commit()
                    dbg(f"{tag} activity log saved")
                except Exception as log_err:
                    conn.rollback()
                    dbg(f"{tag} activity log FAILED (continuing): {log_err}")

                # 5. Notify + email every Head Admin
                for ha in head_admins:
                    try:
                        create_notification(
                            ha['id'],
                            '🔐 Password Change Request',
                            f'{full_name} ({role_display}) requested a password change from the login page.',
                            'password_change_request',
                            link='/admins'
                        )
                    except Exception as n_err:
                        dbg(f"{tag} notification FAILED for {ha['email']}: {n_err}")

                    body_html = f"""
                    <html><body style="font-family:Arial,sans-serif;padding:20px;background:#f4f8f5;">
                        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
                            <h2 style="color:#0f3d2a;">🔐 Password Change Request</h2>
                            <p>Hello <strong>{esc(ha['first_name'])}</strong>,</p>
                            <p>An admin cannot log in and asked for a password change.</p>
                            <table style="background:#f8fafc;border-left:4px solid #1a5d3a;padding:16px;border-radius:10px;width:100%;">
                                <tr><td><strong>Name:</strong> {esc(full_name)}</td></tr>
                                <tr><td><strong>Email:</strong> {esc(requester['email'])}</td></tr>
                                <tr><td><strong>Role:</strong> {role_display}</td></tr>
                            </table>
                            <p style="color:#64748b;font-size:13px;">Open Admin Management to set a new password for this account.</p>
                            <p><a href="{BASE_URL}/admins" style="display:inline-block;background:#0f3d2a;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:700;">Open Admin Management</a></p>
                            <p style="color:#64748b;font-size:12px;line-height:1.6;">If the button doesn't work, copy this link into your browser:<br>
                                <a href="{BASE_URL}/admins" style="color:#228b54;word-break:break-all;">{BASE_URL}/admins</a><br>
                                You will need to log in as Head Admin first.</p>
                        </div>
                    </body></html>
                    """
                    ok = send_email(ha['email'], f'Password Change Request - {role_display}', body_html)
                    dbg(f"{tag} email to head admin {ha['email']}: {'SENT' if ok else 'FAILED (see Brevo error above)'}")
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        dbg(f"{tag} UNEXPECTED ERROR: {e}")
    finally:
        conn.close()

    # TEMPORARY: set DEBUG_PW_REQUEST=1 in .env to see why nothing was sent. Remove after testing.
    if os.getenv('DEBUG_PW_REQUEST') == '1':
        flash('DEBUG: ' + ' | '.join(reasons or ['no steps ran']), 'warning')

    # Same message whether or not the account exists
    flash(generic_msg, 'success')
    return redirect(url_for('login'))

@app.route('/reset-password', methods=['GET'])
def show_reset_page():
    # (inalis: hindi dapat mapalitan ng URL param ang reset_email sa session)
    
    return render_template('reset_password.html')

@app.route('/reset-password', methods=['POST'])
@limiter.limit("10 per minute")
def verify_reset_code():
    # Kukunin natin ang password sa SESSION (galing sa Page 1)
    email = session.get('reset_email', '').strip()
    user_id = session.get('reset_user_id')
    new_password = session.get('reset_new_password')
    
    # CODE LANG ANG HIHINGIN SA FORM (Page 2)
    code = request.form.get('code', '').strip()

    # Check kung may session
    if not email or not user_id or not new_password:
        flash('Session expired. Please enter your email and new password again.', 'danger')
        return redirect(url_for('login'))

    if not code:
        flash('Please enter the 6-digit code.', 'danger')
        return redirect(url_for('show_reset_page'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    
    # I-verify ang Code laban sa Database
    cursor.execute("""
        SELECT pr.*, u.email, u.first_name, u.id as uid
        FROM password_resets pr
        JOIN users u ON pr.user_id = u.id
        WHERE u.email = %s AND pr.code = %s AND pr.used = FALSE AND pr.expires_at > NOW()
        ORDER BY pr.created_at DESC
        LIMIT 1
    """, (email, code))
    reset_record = cursor.fetchone()
    
    if not reset_record:
        conn.close()
        attempts = session.get('reset_attempts', 0) + 1
        session['reset_attempts'] = attempts
        if attempts >= 5:
            for key in ('reset_email', 'reset_new_password', 'reset_user_id', 'reset_attempts'):
                session.pop(key, None)
            flash('Too many incorrect codes. Please request a new reset code.', 'danger')
            return redirect(url_for('login'))
        flash('Invalid or expired code. Please try again.', 'danger')
        return redirect(url_for('show_reset_page'))

    # Kapag tama ang code, dito pa lang natin ise-save ang NEW PASSWORD
    hashed_password = new_password  # naka-hash na sa forgot_password()
    cursor.execute(
        "UPDATE users SET password = %s, password_version = COALESCE(password_version, 0) + 1 WHERE id = %s",
        (hashed_password, reset_record['uid']))
    cursor.execute("UPDATE password_resets SET used = TRUE WHERE id = %s", (reset_record['id'],))
    conn.commit()
    conn.close()

    # Burahin ang session para hindi na magamit muli
    session.pop('reset_email', None)
    session.pop('reset_new_password', None)
    session.pop('reset_user_id', None)

    # Send Confirmation Email
    subject = "Password Changed Successfully - Barangay Sto. Nino"
    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <h2>Password Changed</h2>
        <p>Hello {esc(reset_record['first_name'])},</p>
        <p>Your password has been successfully changed.</p>
        <p>Date: {datetime.datetime.now().strftime('%B %d, %Y %I:%M %p')}</p>
        <p style="color:#ef4444;">If you did not make this change, please contact the Barangay Office immediately.</p>
    </body></html>
    """
    send_email(reset_record['email'], subject, body_html)
    
    flash('Password reset successfully! You can now login with your new password.', 'success')
    return redirect(url_for('login'))

# ============================================================
# MAIN
# ============================================================


# ============================================================
# CHANGE PASSWORD OTP (PARA SA SETTINGS PAGE LANG)
# ============================================================

# Dictionary para i-save temporarily ang OTP para sa change password
settings_otp_storage = {}

# ============================================================
# CHANGE PASSWORD OTP (SESSION-BASED ONLY — NO DICT)
# ============================================================
@app.route('/api/settings/send-otp', methods=['POST'])
@limiter.limit("5 per hour")
def settings_send_otp():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
        
    email = session.get('email')
    if not email:
        return jsonify({'success': False, 'error': 'Email not found'}), 400

    otp = f"{secrets.randbelow(1000000):06d}"
    
    # ✅ I-save sa session (walang dict)
    session['settings_otp_code'] = otp
    session['settings_otp_time'] = datetime.datetime.now().timestamp()
    session['settings_otp_attempts'] = 0  # ✅ Bilang ng maling attempt
    session.modified = True

    subject = "Your Password Change OTP - Barangay Sto. Nino"
    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
            <h2 style="color:#0f3d2a;">Password Change Request</h2>
            <p>Hello,</p>
            <p>You requested to change your password.</p>
            <p>Your 6-digit OTP code is:</p>
            <h1 style="font-size:42px;letter-spacing:12px;font-family:'Courier New',monospace;color:#0f3d2a;text-align:center;">{otp}</h1>
            <p>This code is valid for 5 minutes.</p>
            <p style="color:#dc2626;font-size:12px;">If you did not request this, please ignore this email.</p>
        </div>
    </body></html>
    """
    
    if send_email(email, subject, body_html):
        return jsonify({'success': True, 'message': 'OTP sent successfully'})
    session.pop('settings_otp_code', None)
    session.pop('settings_otp_time', None)
    session.pop('settings_otp_attempts', None)
    session.modified = True
    return jsonify({'success': False, 'error': 'Could not send the code. Please try again.'}), 502

@app.route('/api/settings/verify-otp', methods=['POST'])
@limiter.limit("10 per minute")
def settings_verify_otp():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    data = request.json or {}
    user_otp = (data.get('otp') or '').strip()
    
    saved_otp = session.get('settings_otp_code')
    saved_time = session.get('settings_otp_time', 0)
    attempts = session.get('settings_otp_attempts', 0)

    # ✅ 1. Check kung may OTP
    if not saved_otp:
        return jsonify({'success': False, 'error': 'No OTP requested. Please click Send Code first.'}), 400

    # ✅ 2. Check kung expired (5 mins = 300 seconds)
    if datetime.datetime.now().timestamp() - saved_time > 300:
        session.pop('settings_otp_code', None)
        session.pop('settings_otp_time', None)
        session.pop('settings_otp_attempts', None)
        session.modified = True
        return jsonify({'success': False, 'error': 'OTP has expired. Please request a new one.'}), 400

    # ✅ 3. Check kung sobra na sa attempts (max 5)
    if attempts >= 5:
        session.pop('settings_otp_code', None)
        session.pop('settings_otp_time', None)
        session.pop('settings_otp_attempts', None)
        session.modified = True
        return jsonify({'success': False, 'error': 'Too many failed attempts. Please request a new OTP.'}), 429

    # ✅ 4. Check kung MALI ang OTP
    if saved_otp != user_otp:
        session['settings_otp_attempts'] = attempts + 1
        session.modified = True
        remaining = 5 - (attempts + 1)
        return jsonify({'success': False, 'error': f'Invalid OTP. {remaining} attempt(s) left.'}), 400

    # ✅ 5. TAMA — i-mark as verified (pero huwag pa i-delete ang OTP)
    session['password_otp_verified'] = True
    session['password_otp_verified_at'] = datetime.datetime.now().timestamp()
    session.modified = True
    return jsonify({'success': True, 'message': 'OTP verified'})

# ============================================================
# UPDATE PROFILE OTP SYSTEM
# ============================================================


def _clear_profile_otp():
    for key in ('profile_otp_code', 'profile_otp_email', 'profile_otp_time', 'profile_otp_attempts'):
        session.pop(key, None)


@app.route('/api/profile/send-otp', methods=['POST'])
@limiter.limit("5 per hour")
def profile_send_otp():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip()
    if not email or '@' not in email or '.' not in email.split('@')[-1]:
        return jsonify({'success': False, 'error': 'A valid email is required'}), 400

    now = datetime.datetime.now().timestamp()
    if now - session.get('profile_otp_time', 0) < 60:
        return jsonify({'success': False, 'error': 'Please wait a minute before requesting another code.'}), 429

    otp = f"{secrets.randbelow(1000000):06d}"
    session['profile_otp_code'] = otp
    session['profile_otp_email'] = email
    session['profile_otp_time'] = now
    session['profile_otp_attempts'] = 0
    session.pop('profile_otp_verified_email', None)
    session.pop('profile_otp_verified_at', None)
    session.modified = True

    subject = "Profile Update Verification Code - Barangay Sto. Nino"
    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;">
            <h2 style="color:#0f3d2a;">Profile Update Request</h2>
            <p>Hello,</p>
            <p>You requested to update your profile information. To verify, please enter this 6-digit code:</p>
            <h1 style="font-size:42px;letter-spacing:12px;font-family:'Courier New',monospace;color:#0f3d2a;text-align:center;">{otp}</h1>
            <p>This code is valid for 15 minutes.</p>
        </div>
    </body></html>
    """

    if send_email(email, subject, body_html):
        return jsonify({'success': True, 'message': 'OTP sent successfully'})
    _clear_profile_otp()
    return jsonify({'success': False, 'error': 'Could not send the code. Please try again.'}), 502


@app.route('/api/profile/verify-otp', methods=['POST'])
@limiter.limit("10 per minute")
def profile_verify_otp():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    user_otp = str(data.get('otp') or '').strip()

    saved_otp = session.get('profile_otp_code')
    saved_email = session.get('profile_otp_email')
    saved_time = session.get('profile_otp_time', 0)
    attempts = session.get('profile_otp_attempts', 0)
    now = datetime.datetime.now().timestamp()

    if not saved_otp:
        return jsonify({'success': False, 'error': 'No code requested. Please click Send Code first.'}), 400
    if now - saved_time > PROFILE_OTP_TTL:
        _clear_profile_otp()
        return jsonify({'success': False, 'error': 'Code has expired. Please request a new one.'}), 400
    if attempts >= 5:
        _clear_profile_otp()
        return jsonify({'success': False, 'error': 'Too many failed attempts. Please request a new code.'}), 429
    if not secrets.compare_digest(saved_otp.encode(), user_otp.encode()):
        session['profile_otp_attempts'] = attempts + 1
        session.modified = True
        return jsonify({'success': False, 'error': 'Invalid OTP'}), 400

    # Naka-tie sa email na pinadalhan ng code; chine-check ito ng /user-update-profile
    session['profile_otp_verified_email'] = saved_email
    session['profile_otp_verified_at'] = now
    _clear_profile_otp()
    session.modified = True
    return jsonify({'success': True})


# ============================================================
# HEAD ADMIN DELETE ACCOUNT (WITH SAFEGUARDS + DEBUG)
# ============================================================
@app.route('/head-admin-delete-account', methods=['POST'])
def head_admin_delete_account():
    if 'user_id' not in session or session.get('role') != 'head_admin':
        print("❌ FAILED: Not logged in as head_admin")
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('login'))

    confirm_text = request.form.get('confirm_text', '').strip()
    password = request.form.get('password', '')
    
    # 🔍 DEBUG - Print what we received
    print("\n" + "="*60)
    print("🔍 DELETE ACCOUNT ATTEMPT")
    print(f"   user_id: {session.get('user_id')}")
    print(f"   confirm_text: '{confirm_text}' (length: {len(confirm_text)})")
    print(f"   password provided: {bool(password)} (length: {len(password) if password else 0})")
    print("="*60 + "\n")

    # ✅ SAFEGUARD 1: Confirm text check
    if confirm_text != 'DELETE':
        print(f"❌ SAFEGUARD 1 FAILED: Expected 'DELETE', got '{confirm_text}'")
        flash('Please type DELETE to confirm.', 'danger')
        return redirect(url_for('settings'))
    
    print("✅ SAFEGUARD 1 PASSED")

    if not password:
        print("❌ FAILED: No password provided")
        flash('Please enter your password.', 'danger')
        return redirect(url_for('settings'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    # ✅ SAFEGUARD 2: Verify password
    cursor.execute("SELECT password, email, first_name FROM users WHERE id = %s", (session['user_id'],))
    user = cursor.fetchone()

    if not user:
        print(f"❌ SAFEGUARD 2 FAILED: User ID {session['user_id']} not found in DB")
        conn.close()
        flash('Password is incorrect.', 'danger')
        return redirect(url_for('settings'))

    if not safe_check_password(user['password'], password):
        print(f"❌ SAFEGUARD 2 FAILED: Wrong password for {user['email']}")
        conn.close()
        flash('Password is incorrect.', 'danger')
        return redirect(url_for('settings'))
    
    print(f"✅ SAFEGUARD 2 PASSED (user: {user['email']})")

    # ✅ SAFEGUARD 3: Cannot delete kung siya lang ang Head Admin
    cursor.execute("""
        SELECT COUNT(*) as total FROM users 
        WHERE role = 'head_admin' AND is_verified = TRUE AND id != %s
    """, (session['user_id'],))
    other_admins = cursor.fetchone()['total']
    
    print(f"🔍 SAFEGUARD 3: Other active head admins = {other_admins}")

    if other_admins == 0:
        print(f"❌ SAFEGUARD 3 FAILED: Only 1 head admin (you)")
        conn.close()
        flash('Cannot delete: You are the only active Head Admin. Create another Head Admin account first.', 'danger')
        return redirect(url_for('settings'))
    
    print(f"✅ SAFEGUARD 3 PASSED")

    # ✅ Proceed sa deletion
    user_id = session['user_id']
    try:
        print(f"🗑️ Deleting user ID {user_id}...")
        
        # Anonymize activity logs
        cursor.execute("UPDATE admin_activity_logs SET admin_id = NULL WHERE admin_id = %s", (user_id,))
        
        # Anonymize announcements
        cursor.execute("UPDATE announcements SET created_by = NULL WHERE created_by = %s", (user_id,))
        
        # Delete notifications
        cursor.execute("DELETE FROM notifications WHERE user_id = %s", (user_id,))
        
        # Delete user
        cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
        
        conn.commit()
        conn.close()

        print(f"✅ USER DELETED SUCCESSFULLY (user_id: {user_id})")

        # Clear session
        session.clear()
        session.modified = True

        flash('Your Head Admin account has been permanently deleted. You have been logged out.', 'info')
        return redirect(url_for('login'))

    except Exception as e:
        conn.rollback()
        conn.close()
        print(f"❌ DELETE ERROR: {str(e)}")
        flash(f'Error deleting account: {str(e)}', 'danger')
        return redirect(url_for('settings'))

# ============================================================
# SET-PASSWORD FLOW (replaces auto-login)
# ============================================================
@app.route('/set-password/<string:token>', methods=['GET'])
@limiter.limit("20 per hour")
def set_password_get(token):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT t.id, t.expires_at, u.first_name, u.last_name, u.email, u.role
        FROM auto_login_tokens t
        JOIN users u ON t.user_id = u.id
        WHERE t.token = %s AND t.used = FALSE AND t.expires_at > NOW()
    """, (token,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        flash('This link is invalid or has expired. Please request a new one from the Head Admin.', 'danger')
        return redirect(url_for('login'))
    return render_template('set_password.html',
                           token=token,
                           first_name=row['first_name'],
                           email=row['email'])


@app.route('/set-password/<string:token>', methods=['POST'])
@limiter.limit("10 per hour")
def set_password_post(token):
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    if not new_password or not confirm_password:
        flash('Please fill in all fields.', 'danger')
        return redirect(url_for('set_password_get', token=token))
    if new_password != confirm_password:
        flash('Passwords do not match.', 'danger')
        return redirect(url_for('set_password_get', token=token))
    if len(new_password) < 8:
        flash('Password must be at least 8 characters.', 'danger')
        return redirect(url_for('set_password_get', token=token))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT t.id, t.user_id, u.first_name, u.last_name, u.email, u.role,
                   u.is_verified, u.password_version
            FROM auto_login_tokens t
            JOIN users u ON t.user_id = u.id
            WHERE t.token = %s AND t.used = FALSE AND t.expires_at > NOW()
        """, (token,))
        row = cursor.fetchone()
        if not row:
            flash('This link is invalid or has already been used.', 'danger')
            return redirect(url_for('login'))
        if not row['is_verified']:
            flash('Your account has been deactivated. Please contact the Head Admin.', 'danger')
            return redirect(url_for('login'))

        hashed = generate_password_hash(new_password)
        cursor.execute("""
            UPDATE users
            SET password = %s, temp_password = FALSE,
                password_version = password_version + 1
            WHERE id = %s
        """, (hashed, row['user_id']))
        cursor.execute("UPDATE auto_login_tokens SET used = TRUE WHERE id = %s", (row['id'],))
        cursor.execute("""
            INSERT INTO admin_activity_logs (admin_id, action, document_id, details)
            VALUES (%s, %s, %s, %s)
        """, (row['user_id'], 'password_set', None,
              f"Admin set their own password via email link from {request.remote_addr}"))
        conn.commit()

        cursor.execute("SELECT password_version FROM users WHERE id = %s", (row['user_id'],))
        pv = cursor.fetchone()

        session['user_id'] = row['user_id']
        session['fullname'] = f"{row['first_name']} {row['last_name']}"
        session['email'] = row['email']
        session['role'] = row['role']
        session['temp_password'] = False
        session['password_version'] = pv['password_version'] if pv else 0

        flash('Password set successfully! Welcome to the admin panel.', 'success')

        role = row['role']
        if role == 'head_admin': return redirect(url_for('head_admin_dashboard'))
        elif role == 'admin_documents': return redirect(url_for('sec_admin_dashboard'))
        elif role == 'admin_court_1': return redirect(url_for('court1_dashboard'))
        elif role == 'admin_court_2': return redirect(url_for('court2_dashboard'))
        elif role == 'admin_court_3': return redirect(url_for('court3_dashboard'))
        elif role == 'admin_court_4': return redirect(url_for('court4_dashboard'))
        return redirect(url_for('login'))
    except Exception as e:
        conn.rollback()
        print(f"Set password error: {e}")
        flash('Something went wrong. Please try again.', 'danger')
        return redirect(url_for('set_password_get', token=token))
    finally:
        conn.close()

# AFTER
if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    is_local = not os.getenv('RENDER') and not os.getenv('PRODUCTION')
    debug_mode = is_local and os.getenv('FLASK_DEBUG') == '1'
    app.run(host='127.0.0.1', port=port, debug=debug_mode)
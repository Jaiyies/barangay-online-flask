Barangay Sto. Niño Online Services

A Flask and MySQL web app for barangay services. Residents request documents and apply for venue permits online, and admins review them.

Features

Residents
- Register and log in with email and password, or with Google
- Request documents (clearance, indigency, residency) and track or cancel requests
- Apply for event permits and check venue availability
- View announcements, events, the barangay map and FAQs
- Manage their profile, change or reset their password, delete their account

Admins
- Review document requests and upload final documents
- Review venue bookings, with a calendar and activity logs per court
- Verify documents through token links
- Manage users, admins and announcements, and send email to users
- Change system settings, including maintenance mode

Roles

| Role | Handles |
|---|---|
| `resident` | Own requests and permits |
| `head_admin` | Users, admins, events, documents, system settings |
| `admin_documents` | Document requests |
| `admin_court_1` | Sto. Nino Sports Complex |
| `admin_court_2` | Sto. Nino Basketball Court |
| `admin_court_3` | Sampaguita Covered Court |
| `admin_court_4` | 2nd Street Covered Court |

Requirements

- Python 3
- MySQL or a compatible database such as TiDB Cloud
- Accounts for Google OAuth (Google login), Brevo (email) and, optionally, Cloudinary (file storage)

 Setup

1. Create a virtual environment:

   ```bash
   python -m venv venv
   source venv/bin/activate      # Windows: venv\Scripts\activate
   ```

2. Install the packages:

   ```bash
   pip install flask flask-limiter mysql-connector-python werkzeug "qrcode[pil]" certifi requests cloudinary authlib python-dotenv
   ```

3. Create the database and import the structure from `Dump20261225.sql`:

   ```bash
   mysql -u root -p -e "CREATE DATABASE barangay_online_services"
   mysql -u root -p barangay_online_services -e "source Dump20261225.sql"
   ```

4. Create a `.env` file:

   ```env
   SECRET_KEY=change-me-to-a-long-random-string

   DB_HOST=127.0.0.1
   DB_PORT=3306
   DB_USER=root
   DB_PASSWORD=
   DB_NAME=barangay_online_services
   # DB_SSL=1            # for TiDB Cloud

   BASE_URL=http://127.0.0.1:5000

   GOOGLE_CLIENT_ID=
   GOOGLE_CLIENT_SECRET=

   BREVO_API_KEY=
   MAIL_SENDER_EMAIL=

   CLOUDINARY_CLOUD_NAME=
   CLOUDINARY_API_KEY=
   CLOUDINARY_API_SECRET=
   ```

   Only `SECRET_KEY` is required for the app to start. Without all three Cloudinary values, uploads are saved in `uploads/`.

5. For Google login, add this redirect URI in Google Cloud Console (match your `BASE_URL`):

   ```
   http://127.0.0.1:5000/login/google/authorized
   ```

6. Run the app:

   ```bash
   python app.py
   ```

   Open http://127.0.0.1:5000. Set `FLASK_DEBUG=1` for debug mode on your own computer only.

## Database

The schema is in `Dump20261225.sql` (structure only, no data), exported from TiDB Cloud.

| Table | Stores |
|---|---|
| `users` | Resident and admin accounts |
| `document_requests` | Document applications and their status |
| `event_permits` | Venue permit applications |
| `announcements` | Barangay announcements |
| `announcement_reads` | Which users have read which announcement |
| `notifications` | User notifications |
| `admin_activity_logs` | Admin actions |
| `auto_login_tokens` | Set-password link tokens |
| `password_resets` | Password reset codes |
| `system_config` | Barangay details and maintenance mode |
| `activity_logs` | User activity (not used by `app.py`) |
| `admin_otps` | Admin one-time codes (not used by `app.py`) |

Most tables link to `users` through a foreign key.

First head admin

If your database has no head admin yet, register a normal account, then run:

```sql
UPDATE users SET role = 'head_admin', is_verified = TRUE WHERE email = 'you@example.com';
```

Deployment notes

- The code is set up for Render. Put the variables from `.env` in the Environment settings, and set `DB_HOST` to your hosted database.
- `python app.py` listens only on `127.0.0.1`, so use a production server, for example `pip install gunicorn` then `gunicorn app:app`.
- Do not set `DEBUG_PW_REQUEST=1` in production. It shows debugging details on the password request page.
- Keep `.env` out of Git.
Project files

`app.py` also needs a `templates/` folder (including `templates/admin/`) and most likely a `static/` folder for CSS, JavaScript and images.

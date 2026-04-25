import os
import mimetypes
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, abort
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from models.recommendation_model import recommend_groups, recommend_partners
from flask_mail import Mail, Message as MailMessage
from itsdangerous import URLSafeTimedSerializer
import warnings
with warnings.catch_warnings():
    warnings.simplefilter('ignore', FutureWarning)
    import google.generativeai as genai
import requests as http_requests
from dotenv import load_dotenv
from pymongo import MongoClient
from bson.objectid import ObjectId
from bson.errors import InvalidId

# Load Environment Variables from .env file
load_dotenv()

app = Flask(__name__)
# Ensure secret key works locally and safely in production
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'educonnect_secret_key_123')

# MongoDB Configuration
MONGO_URI = os.environ.get('MONGO_URI', 'mongodb://localhost:27017/educonnect')
client = MongoClient(MONGO_URI)
db = client.get_default_database() if 'mongodb+srv' in MONGO_URI else client.educonnect

app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

# Configuration for Flask-Mail
app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME', 'mock.educonnect@gmail.com')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD', 'dummy_password')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_USERNAME', 'mock.educonnect@gmail.com')
mail = Mail(app)

serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])

# Ensure upload directory exists
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# ----------------- HELPER CLASSES (To keep code clean) -----------------
class MongoObject:
    def __init__(self, data):
        if data:
            for key, value in data.items():
                setattr(self, key, value)
            self.id = str(data.get('_id'))

    def __getattr__(self, name):
        # Default to empty string for common missing profile fields
        return ""

    @property
    def initials(self):
        if not hasattr(self, 'name') or not self.name:
            return "?"
        parts = self.name.split()
        if len(parts) >= 2:
            return (parts[0][0] + parts[-1][0]).upper()
        return parts[0][0].upper()

# MIME for uploads/downloads (OS registry is often incomplete on Windows)
_RESOURCE_EXT_TO_MIME = {
    '.pdf': 'application/pdf',
    '.doc': 'application/msword',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xls': 'application/vnd.ms-excel',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.ppt': 'application/vnd.ms-powerpoint',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.odt': 'application/vnd.oasis.opendocument.text',
    '.ods': 'application/vnd.oasis.opendocument.spreadsheet',
    '.odp': 'application/vnd.oasis.opendocument.presentation',
    '.txt': 'text/plain; charset=utf-8',
    '.csv': 'text/csv; charset=utf-8',
    '.json': 'application/json',
    '.zip': 'application/zip',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.svg': 'image/svg+xml',
}


def _resource_file_extension(resource):
    for key in ('file_name', 'file_path'):
        name = resource.get(key)
        if not name:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext:
            return ext
    return ''


def mime_type_for_resource(resource):
    ext = _resource_file_extension(resource)
    if ext in _RESOURCE_EXT_TO_MIME:
        return _RESOURCE_EXT_TO_MIME[ext]
    for key in ('file_name', 'file_path'):
        name = resource.get(key)
        if not name:
            continue
        guessed, _ = mimetypes.guess_type(name)
        if guessed:
            return guessed
    return 'application/octet-stream'


def _mime_inline_ok(mime_type):
    """Types browsers can show in-tab (correct Content-Type + inline disposition)."""
    if not mime_type:
        return False
    base = mime_type.split(';')[0].strip()
    if base == 'application/pdf':
        return True
    if base.startswith('image/'):
        return True
    if base.startswith('text/'):
        return True
    return False


def safe_resource_download_name(resource):
    name = (resource.get('file_name') or '').strip()
    if name:
        return name
    path = resource.get('file_path') or ''
    base = os.path.basename(path)
    return base or 'download'


def object_id_or_404(id_str):
    """Parse a MongoDB ObjectId from URL params; invalid IDs return 404 instead of 500."""
    try:
        return ObjectId(id_str)
    except InvalidId:
        abort(404)

# ----------------- MIDDLEWARE -----------------

def login_required(func):
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in to access this page.', 'danger')
            return redirect(url_for('login'))
        return func(*args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

@app.context_processor
def inject_user():
    if 'user_id' in session:
        user_data = db.users.find_one({'_id': ObjectId(session['user_id'])})
        if user_data:
            return dict(current_user=MongoObject(user_data))
    return dict(current_user=None)


# ----------------- MODULE 1: HOME PAGE -----------------

@app.route('/')
def index():
    total_users = db.users.count_documents({})
    active_users = db.users.count_documents({'is_active': True})
    inactive_users = total_users - active_users
    total_groups = db.groups.count_documents({})
    
    our_features = [
        {"icon": "🎯", "color": "indigo", "title": "Smart Matching", "desc": "Our ML engine finds the perfect study partners and groups based on your subject, skill level, and schedule."},
        {"icon": "💬", "color": "teal", "title": "Real-Time Collaboration", "desc": "Virtual discussion rooms allow students to share ideas, chat in real time, and learn together effectively."},
        {"icon": "🧠", "color": "emerald", "title": "AI-Powered Recommendations", "desc": "Our AI system recommends groups and resources tailored to your interests and abilities."},
        {"icon": "📁", "color": "blue", "title": "Resource Sharing", "desc": "Easily upload and access shared study materials. Build a comprehensive knowledge base together with your group."}
    ]
    
    return render_template('index.html',
                           total_users=total_users,
                           active_users=active_users,
                           inactive_users=inactive_users,
                           total_groups=total_groups,
                           our_features=our_features)

@app.route('/api/stats')
def api_stats():
    total_users = db.users.count_documents({})
    active_users = db.users.count_documents({'is_active': True})
    inactive_users = total_users - active_users
    total_groups = db.groups.count_documents({})
    return jsonify({
        'total_registered': total_users,
        'active_users': active_users,
        'inactive_users': inactive_users,
        'total_groups': total_groups
    })


# ----------------- MODULE 2: USER AUTHENTICATION -----------------

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        name = request.form.get('name')
        email = request.form.get('email')
        password = request.form.get('password')
        subjects = request.form.get('subjects')
        skill_level = request.form.get('skill_level')
        availability = request.form.get('availability')

        existing_user = db.users.find_one({'email': email})
        if existing_user:
            flash('Email already registered! Please log in.', 'danger')
            return redirect(url_for('login'))

        hashed_pw = generate_password_hash(password)
        new_user = {
            'name': name,
            'email': email,
            'password_hash': hashed_pw,
            'subjects': subjects,
            'skill_level': skill_level,
            'availability': availability,
            'learning_goals': "",
            'is_active': True,
            'is_verified': False,
            'last_login': None
        }
        user_id = db.users.insert_one(new_user).inserted_id
        
        token = serializer.dumps(email, salt='email-confirm-salt')
        confirm_url = url_for('confirm_email', token=token, _external=True)
        
        try:
            msg = MailMessage("Confirm your EduConnect Email", recipients=[email])
            msg.body = f"Welcome {name}! Please click the link to verify your email endpoint:\n\n{confirm_url}"
            
            if app.config['MAIL_USERNAME'] == 'mock.educonnect@gmail.com':
                with open(os.path.join(app.root_path, 'latest_email.txt'), 'w') as f:
                    f.write(msg.body)
                db.users.update_one({'_id': user_id}, {'$set': {'is_verified': True}})
                flash('Registration successful! Please check your email to verify your account.', 'success')
            else:
                mail.send(msg)
                flash('Registration successful! Please check your email to verify your account.', 'success')
        except Exception as e:
            flash('Registration successful! (Email verify in offline safe-mode. You can login)', 'warning')
            db.users.update_one({'_id': user_id}, {'$set': {'is_verified': True}})

        return redirect(url_for('login'))
        
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        
        user = db.users.find_one({'email': email})
        if user and check_password_hash(user['password_hash'], password):
            if not user.get('is_verified', True):
                flash('Please check your email and verify your account before logging in.', 'warning')
                return redirect(url_for('login'))
                
            session['user_id'] = str(user['_id'])
            db.users.update_one({'_id': user['_id']}, {'$set': {'last_login': datetime.now(timezone.utc), 'is_active': True}})
            flash('Logged in successfully!', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('Invalid email or password.', 'danger')
            
    return render_template('login.html')

@app.route('/confirm/<token>')
def confirm_email(token):
    try:
        email = serializer.loads(token, salt='email-confirm-salt', max_age=3600)
    except Exception:
        flash('The confirmation link is invalid or has expired.', 'danger')
        return redirect(url_for('login'))
        
    user = db.users.find_one({'email': email})
    if not user:
        return "User not found", 404
        
    if user.get('is_verified', False):
        flash('Account already verified securely. Please login.', 'info')
    else:
        db.users.update_one({'_id': user['_id']}, {'$set': {'is_verified': True}})
        flash('You have successfully verified your email securely. Welcome!', 'success')
        
    return redirect(url_for('login'))

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('index'))


# ----------------- MODULE 3: USER PROFILE -----------------

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    user_data = db.users.find_one({'_id': ObjectId(session['user_id'])})
    if request.method == 'POST':
        updated_data = {
            'subjects': request.form.get('subjects'),
            'skill_level': request.form.get('skill_level'),
            'availability': request.form.get('availability'),
            'learning_goals': request.form.get('learning_goals')
        }
        db.users.update_one({'_id': ObjectId(session['user_id'])}, {'$set': updated_data})
        flash('Profile updated successfully!', 'success')
        return redirect(url_for('profile'))
        
    return render_template('profile.html', user=MongoObject(user_data))


# ----------------- MODULE 4: DASHBOARD -----------------

@app.route('/dashboard')
@login_required
def dashboard():
    user_data = db.users.find_one({'_id': ObjectId(session['user_id'])})
    user = MongoObject(user_data)
    
    # Joined groups
    memberships = list(db.group_members.find({'user_id': ObjectId(session['user_id'])}))
    group_ids = [m['group_id'] for m in memberships]
    joined_groups_data = list(db.groups.find({'_id': {'$in': group_ids}}))
    joined_groups = [MongoObject(g) for g in joined_groups_data]
    
    # Upcoming sessions
    upcoming_sessions = list(db.study_sessions.find({'group_id': {'$in': group_ids}}))
    
    # Smart Recommendations
    all_groups_data = list(db.groups.find({}))
    all_groups = [MongoObject(g) for g in all_groups_data]
    recommended_groups = recommend_groups(user, all_groups)
    
    return render_template('dashboard.html', 
                           user=user, 
                           joined_groups=joined_groups, 
                           upcoming_sessions=upcoming_sessions,
                           recommended_groups=recommended_groups)


# ----------------- MODULE 5: STUDY GROUP MANAGEMENT -----------------

@app.route('/groups')
@login_required
def groups():
    all_groups_data = list(db.groups.find({}))
    all_groups = [MongoObject(g) for g in all_groups_data]
    
    memberships = list(db.group_members.find({'user_id': ObjectId(session['user_id'])}))
    joined_group_ids = [str(m['group_id']) for m in memberships]
    
    return render_template('groups.html', groups=all_groups, joined_group_ids=joined_group_ids)

@app.route('/groups/create', methods=['GET', 'POST'])
@login_required
def create_group():
    if request.method == 'POST':
        new_group = {
            'name': request.form.get('name'),
            'subject': request.form.get('subject'),
            'description': request.form.get('description'),
            'meeting_time': request.form.get('meeting_time'),
            'creator_id': ObjectId(session['user_id'])
        }
        group_id = db.groups.insert_one(new_group).inserted_id
        
        # Add creator as a member automatically
        db.group_members.insert_one({
            'group_id': group_id,
            'user_id': ObjectId(session['user_id']),
            'joined_at': datetime.now(timezone.utc)
        })
        
        flash('Study group created successfully!', 'success')
        return redirect(url_for('group_detail', group_id=str(group_id)))
        
    return render_template('create_group.html')

@app.route('/groups/<group_id>')
@login_required
def group_detail(group_id):
    gid = object_id_or_404(group_id)
    group_data = db.groups.find_one({'_id': gid})
    if not group_data:
        return "Group not found", 404
        
    # Get creator name
    creator = db.users.find_one({'_id': group_data['creator_id']})
    group_data['creator'] = MongoObject(creator) if creator else None
    group = MongoObject(group_data)
    
    user_id = ObjectId(session['user_id'])
    is_member = db.group_members.find_one({'group_id': gid, 'user_id': user_id}) is not None
    
    messages_data = list(db.messages.find({'group_id': gid}).sort('timestamp', 1))
    for m in messages_data:
        sender = db.users.find_one({'_id': m['user_id']})
        m['sender'] = MongoObject(sender) if sender else None
    messages = [MongoObject(m) for m in messages_data]
    
    resources = [MongoObject(r) for r in db.resources.find({'group_id': gid}).sort('upload_time', -1)]
    sessions = list(db.study_sessions.find({'group_id': gid}).sort('date', 1))
    
    # Recommend partners
    user_data = db.users.find_one({'_id': user_id})
    all_users_data = list(db.users.find({}))
    recommended_partners = recommend_partners(MongoObject(user_data), [MongoObject(u) for u in all_users_data])
    
    return render_template('group_detail.html', 
                           group=group, 
                           is_member=is_member,
                           messages=messages,
                           resources=resources,
                           sessions=sessions,
                           recommended_partners=recommended_partners)

@app.route('/groups/<group_id>/join')
@login_required
def join_group(group_id):
    gid = object_id_or_404(group_id)
    user_id = ObjectId(session['user_id'])
    
    existing = db.group_members.find_one({'group_id': gid, 'user_id': user_id})
    if not existing:
        db.group_members.insert_one({
            'group_id': gid,
            'user_id': user_id,
            'joined_at': datetime.now(timezone.utc)
        })
        flash('You have successfully joined the group!', 'success')
    return redirect(url_for('group_detail', group_id=group_id))

@app.route('/groups/<group_id>/leave')
@login_required
def leave_group(group_id):
    gid = object_id_or_404(group_id)
    user_id = ObjectId(session['user_id'])
    
    db.group_members.delete_one({'group_id': gid, 'user_id': user_id})
    flash('You have left the group.', 'info')
    return redirect(url_for('dashboard'))


# ----------------- MODULE 7: REAL TIME DISCUSSION -----------------

@app.route('/groups/<group_id>/message', methods=['POST'])
@login_required
def send_message(group_id):
    content = request.form.get('content')
    if content:
        db.messages.insert_one({
            'content': content,
            'group_id': object_id_or_404(group_id),
            'user_id': ObjectId(session['user_id']),
            'timestamp': datetime.now(timezone.utc)
        })
    return redirect(url_for('group_detail', group_id=group_id))


# ----------------- MODULE 8: RESOURCE SHARING -----------------

@app.route('/groups/<group_id>/upload', methods=['POST'])
@login_required
def upload_resource(group_id):
    if 'file' not in request.files:
        flash('No file part', 'danger')
        return redirect(url_for('group_detail', group_id=group_id))
        
    file = request.files['file']
    if file.filename == '':
        flash('No selected file', 'danger')
        return redirect(url_for('group_detail', group_id=group_id))
        
    if file:
        filename = secure_filename(file.filename)
        if not filename:
            ext = os.path.splitext(file.filename)[1]
            ext = ''.join(c for c in ext if c.isalnum() or c in '.-_')[:12]
            if ext and not ext.startswith('.'):
                ext = '.' + ext
            filename = f"file{ext or '.bin'}"
        safe_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
        file_path = os.path.join(app.config['UPLOAD_FOLDER'], safe_filename)
        file.save(file_path)
        
        db.resources.insert_one({
            'file_name': filename,
            'file_path': safe_filename,
            'group_id': object_id_or_404(group_id),
            'uploader_id': ObjectId(session['user_id']),
            'upload_time': datetime.now(timezone.utc)
        })
        flash('Resource uploaded successfully!', 'success')
        
    return redirect(url_for('group_detail', group_id=group_id))

@app.route('/download/<resource_id>')
@login_required
def download_resource(resource_id):
    from flask import send_from_directory
    resource = db.resources.find_one({'_id': object_id_or_404(resource_id)})
    if not resource:
        return "File not found", 404

    mime_type = mime_type_for_resource(resource)
    as_attachment = not _mime_inline_ok(mime_type)

    return send_from_directory(
        app.config['UPLOAD_FOLDER'],
        resource['file_path'],
        as_attachment=as_attachment,
        download_name=safe_resource_download_name(resource),
        mimetype=mime_type
    )

@app.route('/delete/<resource_id>')
@login_required
def delete_resource(resource_id):
    resource = db.resources.find_one({'_id': object_id_or_404(resource_id)})
    if not resource:
        flash('Resource not found.', 'danger')
        return redirect(url_for('dashboard'))
        
    group = db.groups.find_one({'_id': resource['group_id']})
    if not group:
        flash('Group not found.', 'danger')
        return redirect(url_for('dashboard'))
    user_id = ObjectId(session['user_id'])

    if resource['uploader_id'] != user_id and group['creator_id'] != user_id:
        flash('You do not have permission to delete this file.', 'danger')
        return redirect(url_for('group_detail', group_id=str(resource['group_id'])))

    file_full_path = os.path.join(app.config['UPLOAD_FOLDER'], resource['file_path'])
    if os.path.exists(file_full_path):
        os.remove(file_full_path)

    db.resources.delete_one({'_id': resource['_id']})
    flash('Resource deleted successfully.', 'success')
    return redirect(url_for('group_detail', group_id=str(resource['group_id'])))

# ----------------- MODULE 9: STUDY SESSION SCHEDULING -----------------

@app.route('/groups/<group_id>/session', methods=['POST'])
@login_required
def schedule_session(group_id):
    topic = request.form.get('topic')
    date = request.form.get('date')
    time = request.form.get('time')
    
    if topic and date and time:
        db.study_sessions.insert_one({
            'topic': topic,
            'date': date,
            'time': time,
            'group_id': object_id_or_404(group_id),
            'organizer_id': ObjectId(session['user_id'])
        })
        flash('Study session scheduled!', 'success')
        
    return redirect(url_for('group_detail', group_id=group_id))

# ----------------- MODULE 10: AI CHATBOT (STUDY GROUP) -----------------

@app.route('/groups/<group_id>/ask_ai', methods=['POST'])
@login_required
def ask_ai(group_id):
    data = request.get_json()
    query = data.get('query', '').strip()
    
    if not query:
        return jsonify({'error': 'Query cannot be empty.'}), 400

    # Get group details, members, and resources for context
    gid = object_id_or_404(group_id)
    group_data = db.groups.find_one({'_id': gid})
    if not group_data:
        return jsonify({'error': 'Group not found.'}), 404
        
    subject = group_data.get('subject', 'General')
    
    # Get members
    memberships = list(db.group_members.find({'group_id': gid}))
    member_ids = [m['user_id'] for m in memberships]
    members_data = list(db.users.find({'_id': {'$in': member_ids}}, {'name': 1}))
    member_names = ", ".join([u['name'] for u in members_data])
    
    # Get resources
    resources_data = list(db.resources.find({'group_id': gid}, {'file_name': 1}))
    resource_names = ", ".join([r['file_name'] for r in resources_data]) if resources_data else "No files uploaded yet."

    api_key = os.environ.get('GEMINI_API_KEY')
    
    system_prompt = (
        f"You are a helpful academic AI assistant for a study group focused on '{subject}'.\n"
        f"Group Context:\n"
        f"- Members: {member_names}\n"
        f"- Available Resources: {resource_names}\n\n"
        f"Provide clear, accurate, and educational answers. If a student asks about available materials, "
        f"mention the specific files listed above."
    )
    
    # --- Strategy: Use Gemini if key is provided, otherwise use free Pollinations AI ---
    if api_key:
        try:
            genai.configure(api_key=api_key)
            model = genai.GenerativeModel('gemini-1.5-flash')
            full_prompt = f"{system_prompt}\n\nStudent Question: {query}"
            response = model.generate_content(full_prompt)
            if response and response.text:
                return jsonify({'response': response.text})
        except Exception as e:
            print(f"Gemini API Error: {str(e)}")
            # Fall through to free AI

    # --- Free AI using Pollinations.ai (no API key needed) ---
    try:
        ai_response = http_requests.post(
            'https://text.pollinations.ai/',
            json={
                'messages': [
                    {'role': 'system', 'content': f"{system_prompt} Keep it under 300 words."},
                    {'role': 'user', 'content': query}
                ],
                'model': 'openai',
                'seed': 42
            },
            headers={'Content-Type': 'application/json'},
            timeout=30
        )
        if ai_response.status_code == 200 and ai_response.text.strip():
            return jsonify({'response': ai_response.text.strip()})
        else:
            return jsonify({'response': 'AI could not generate a response right now. Please try again.'})
    except Exception as e:
        print(f"Free AI Error: {str(e)}")
        return jsonify({'response': 'The AI service is temporarily unavailable. Please try again later.'})

# ----------------- MODULE 11: GLOBAL AI CHATBOT -----------------

@app.route('/api/chat', methods=['POST'])
def global_chat():
    data = request.get_json()
    user_message = data.get('message', '').strip()
    
    if not user_message:
        return jsonify({'message': 'Query cannot be empty.'}), 400
        
    api_key = os.environ.get('GEMINI_API_KEY')
    
    if api_key:
        try:
            genai.configure(api_key=api_key)
            model = genai.GenerativeModel('gemini-1.5-flash')
            system_prompt = "You are EduConnect AI, a friendly and knowledgeable academic assistant."
            full_prompt = f"{system_prompt}\n\nUser: {user_message}"
            response = model.generate_content(full_prompt)
            if response and response.text:
                return jsonify({'response': response.text})
        except Exception as e:
            print(f"Gemini API Error: {str(e)}")

    # --- Free AI using Pollinations.ai ---
    try:
        ai_response = http_requests.post(
            'https://text.pollinations.ai/',
            json={
                'messages': [
                    {'role': 'system', 'content': 'You are EduConnect AI, a friendly academic assistant. Help students with studies. Keep responses concise and helpful (max 250 words).'},
                    {'role': 'user', 'content': user_message}
                ],
                'model': 'openai',
                'seed': 42
            },
            headers={'Content-Type': 'application/json'},
            timeout=30
        )
        if ai_response.status_code == 200 and ai_response.text.strip():
            return jsonify({'response': ai_response.text.strip()})
        else:
            return jsonify({'message': 'I could not generate a response. Please try again.'}), 500
    except Exception as e:
        print(f"Free AI Error: {str(e)}")
        return jsonify({'message': 'AI service temporarily unavailable. Please try again later.'}), 500

# ----------------- CUSTOM ERROR HANDLERS -----------------
@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_server_error(e):
    # MongoDB doesn't require session rollback in the same way as SQL
    return render_template('500.html'), 500

# ----------------- SETUP AND RUN -----------------

if __name__ == '__main__':
    app.run(debug=True, port=5001)

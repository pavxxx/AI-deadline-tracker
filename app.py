from flask import Flask, render_template, request, jsonify, redirect, url_for
import sqlite3
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
import smtplib
from email.mime.text import MIMEText
import logging
import os
from dotenv import load_dotenv

# Load environment variables securely from .env
load_dotenv()

app = Flask(__name__)
DB_FILE = 'deadlines.db'

# === CONFIGURATION ===
# Email settings - loaded safely from .env file
SENDER_EMAIL = os.environ.get("SENDER_EMAIL")
SENDER_PASSWORD = os.environ.get("SENDER_PASSWORD")
RECEIVER_EMAIL = os.environ.get("RECEIVER_EMAIL")

def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            due_date DATETIME NOT NULL,
            priority TEXT,
            alert_1day_sent BOOLEAN DEFAULT 0,
            alert_1hour_sent BOOLEAN DEFAULT 0,
            status TEXT DEFAULT 'pending'
        )
    ''')
    
    # Check if status column exists, if not, alter table
    cursor = conn.execute('PRAGMA table_info(tasks)')
    columns = [info[1] for info in cursor.fetchall()]
    if 'status' not in columns:
        c.execute("ALTER TABLE tasks ADD COLUMN status TEXT DEFAULT 'pending'")
        
    c.execute('''
        CREATE TABLE IF NOT EXISTS user_stats (
            id INTEGER PRIMARY KEY,
            current_xp INTEGER DEFAULT 0,
            level INTEGER DEFAULT 1,
            streak INTEGER DEFAULT 0,
            last_completed_date DATE
        )
    ''')
    
    # Initialize user stats if empty
    c.execute('SELECT COUNT(*) FROM user_stats')
    if c.fetchone()[0] == 0:
        c.execute('INSERT INTO user_stats (current_xp, level, streak, last_completed_date) VALUES (0, 1, 0, "2000-01-01")')
        
    conn.commit()
    conn.close()

def calculate_priority(due_date):
    now = datetime.now()
    delta = due_date - now
    if delta.total_seconds() < 86400: # < 1 day
        return "HIGH"
    elif delta.total_seconds() < 259200: # < 3 days
        return "MEDIUM"
    else:
        return "LOW"

def get_base_xp(priority):
    if priority == 'HIGH':
        return 50
    elif priority == 'MEDIUM':
        return 30
    return 10

def get_level_threshold(level):
    return level * 100 # Level 1=100, Level 2=200, Level 3=300

@app.route('/')
def index():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    
    # Get user stats
    c.execute('SELECT * FROM user_stats WHERE id = 1')
    user_stats = dict(c.fetchone())
    level_threshold = get_level_threshold(user_stats['level'])
    xp_progress = (user_stats['current_xp'] / level_threshold) * 100
    user_stats['xp_progress'] = min(max(xp_progress, 0), 100) # Clamp 0 to 100
    user_stats['level_threshold'] = level_threshold
    
    c.execute('SELECT * FROM tasks ORDER BY due_date ASC')
    tasks = c.fetchall()
    
    # Process tasks to determine if they are urgent (< 1 day) and recalculate priority dynamically
    processed_tasks = []
    now = datetime.now()
    
    recommended_task = None
    
    for t in tasks:
        task_dict = dict(t)
        if task_dict['status'] == 'pending':
            due_date = datetime.strptime(t['due_date'], '%Y-%m-%d %H:%M:%S')
            delta = due_date - now
            is_urgent = delta.total_seconds() > 0 and delta.total_seconds() < 86400
            is_past = delta.total_seconds() < 0
            priority = calculate_priority(due_date)
            
            # update dynamic priority in DB for consistency
            c.execute('UPDATE tasks SET priority = ? WHERE id = ?', (priority, t['id']))
            conn.commit()
            
            task_dict['due_date_str'] = due_date.strftime('%b %d, %Y %I:%M %p')
            task_dict['is_urgent'] = is_urgent
            task_dict['is_past'] = is_past
            task_dict['priority'] = priority
            task_dict['xp_value'] = get_base_xp(priority)
            processed_tasks.append(task_dict)
        else: # completed
            due_date = datetime.strptime(t['due_date'], '%Y-%m-%d %H:%M:%S')
            task_dict['due_date_str'] = due_date.strftime('%b %d, %Y %I:%M %p')
            processed_tasks.append(task_dict)
    
    # AI Feature: Recommend next task based on nearest deadline & highest priority
    # Filter out past tasks
    pending_tasks = [t for t in processed_tasks if t['status'] == 'pending' and not t.get('is_past', False)]
    if pending_tasks:
        # Sort by priority (HIGH, MEDIUM, LOW) and then by due date
        # HIGH = 1, MEDIUM = 2, LOW = 3
        def sort_key(task):
            prio_val = 1 if task['priority'] == 'HIGH' else (2 if task['priority'] == 'MEDIUM' else 3)
            return (prio_val, datetime.strptime(task['due_date'], '%Y-%m-%d %H:%M:%S'))
        recommended_task = min(pending_tasks, key=sort_key)
        
    conn.close()
    return render_template('index.html', tasks=processed_tasks, recommended_task=recommended_task, user_stats=user_stats)

@app.route('/add', methods=['POST'])
def add_task():
    title = request.form.get('title')
    due_date_str = request.form.get('due_date') # Format comes from HTML datetime-local: YYYY-MM-DDTHH:MM
    
    if title and due_date_str:
        due_date = datetime.strptime(due_date_str, '%Y-%m-%dT%H:%M')
        priority = calculate_priority(due_date)
        
        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()
        c.execute('''
            INSERT INTO tasks (title, due_date, priority, status)
            VALUES (?, ?, ?, 'pending')
        ''', (title, due_date.strftime('%Y-%m-%d %H:%M:%S'), priority))
        conn.commit()
        conn.close()
        
    return redirect(url_for('index'))

@app.route('/complete/<int:task_id>')
def complete_task(task_id):
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    
    c.execute('SELECT * FROM tasks WHERE id = ?', (task_id,))
    task = c.fetchone()
    
    if task and task['status'] == 'pending':
        priority = task['priority']
        xp_gain = get_base_xp(priority)
        
        c.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
        
        c.execute('SELECT * FROM user_stats WHERE id = 1')
        user_stats = dict(c.fetchone())
        
        new_xp = user_stats['current_xp'] + xp_gain
        new_level = user_stats['level']
        level_threshold = get_level_threshold(new_level)
        
        if new_xp >= level_threshold:
            new_level += 1
            new_xp = new_xp - level_threshold
            
        today = datetime.now().date().isoformat()
        last_date = user_stats['last_completed_date']
        streak = user_stats['streak']
        
        if last_date != today:
            streak += 1
            
        c.execute('''
            UPDATE user_stats 
            SET current_xp = ?, level = ?, streak = ?, last_completed_date = ?
            WHERE id = 1
        ''', (new_xp, new_level, streak, today))
        
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/delete/<int:task_id>')
def delete_task(task_id):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

# === REMINDER SYSTEM (APScheduler) ===
def send_email(subject, body):
    # Only try to send email if SENDER_PASSWORD isn't the default placeholder
    if SENDER_PASSWORD == "your_app_password" or not SENDER_PASSWORD:
        logging.warning("Email not sent: Password not configured.")
        return
        
    try:
        msg = MIMEText(body)
        msg['Subject'] = subject
        msg['From'] = SENDER_EMAIL
        msg['To'] = RECEIVER_EMAIL

        # Use Gmail's SMTP server as default
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.sendmail(SENDER_EMAIL, RECEIVER_EMAIL, msg.as_string())
        server.quit()
        logging.info(f"Email sent: {subject}")
    except Exception as e:
        logging.error(f"Failed to send email: {e}")

def check_deadlines():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    now = datetime.now()
    
    # ensure it only checks pending tasks
    c.execute("SELECT * FROM tasks WHERE status = 'pending' AND (alert_1hour_sent = 0 OR alert_1day_sent = 0)")
    tasks = c.fetchall()
    
    for t in tasks:
        due_date = datetime.strptime(t['due_date'], '%Y-%m-%d %H:%M:%S')
        delta = due_date - now
        delta_seconds = delta.total_seconds()
        
        # 1 day alert (between 23 and 24 hours left)
        if 82800 <= delta_seconds <= 86400 and not t['alert_1day_sent']:
            send_email(
                f"Deadline Reminder: {t['title']} (1 Day Left)", 
                f"Your task '{t['title']}' is due in 1 day on {t['due_date']}."
            )
            c.execute('UPDATE tasks SET alert_1day_sent = 1 WHERE id = ?', (t['id'],))
            
        # 1 hour alert (between 0 and 60 minutes left)
        elif 0 < delta_seconds <= 3600 and not t['alert_1hour_sent']:
            send_email(
                f"URGENT Deadline: {t['title']} (1 Hour Left)", 
                f"Your task '{t['title']}' is due in less than 1 hour on {t['due_date']}!"
            )
            c.execute('UPDATE tasks SET alert_1hour_sent = 1 WHERE id = ?', (t['id'],))
            
    conn.commit()
    conn.close()

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    init_db()
    
    # Setup Background Scheduler
    scheduler = BackgroundScheduler()
    # Check deadlines every minute
    scheduler.add_job(func=check_deadlines, trigger="interval", minutes=1)
    scheduler.start()
    
    try:
        app.run(debug=True, use_reloader=False) # Important: use_reloader=False avoids duplicated scheduler jobs
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()

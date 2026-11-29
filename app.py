from flask import Flask, render_template, request, redirect, url_for, flash,jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from werkzeug.security import generate_password_hash, check_password_hash
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import logging
import threading
import numpy as np
import dateparser
import math
import re
import json
import os
import requests
import sentry_sdk
from sentry_sdk.integrations.flask import FlaskIntegration
from scraper import get_gameweek_teams, get_results, get_round_scores, get_next_start_time, get_round_start_time
from datetime import datetime,timedelta
from itsdangerous import URLSafeTimedSerializer
import pandas as pd

try:
    import jwt as _pyjwt
    _pyjwt_available = True
except ImportError:
    _pyjwt_available = False

FIREBASE_PROJECT_ID = 'golden-picks-9f1e1'

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
)
logger = logging.getLogger('golden_picks')

# Sentry (error monitoring) — set SENTRY_DSN env var on Render to enable
sentry_dsn = os.environ.get('SENTRY_DSN')
if sentry_dsn:
    sentry_sdk.init(dsn=sentry_dsn, integrations=[FlaskIntegration()], traces_sample_rate=0.1)

TEAM_MAPS = {"Burnley":"BUR","Sunderland":"SUN","Leeds": "LEE","Leicester": "LEI", "ManchesterCity":"MCI","Liverpool":"LIV","WestHam":"WHU","Chelsea":"CHE","Ipswich":"IPS","Arsenal":"ARS","Brentford":"BRE","CrystalPalace":"CRY","Southampton":"SOU","Tottenham":"TOT","Wolves":"WOL","AstonVilla":"AVL","Brighton":"BHA","Fulham":"FUL","Bournemouth":"BOU","Newcastle":"NEW","ManchesterUtd":"MUN","Everton":"EVE","Nottingham":"NFO","Coventry":"COV","Hull":"HUL"}
REVERSE_TEAM_MAPS = {value:key for key,value in TEAM_MAPS.items()}

TEAM_MAPS_2 = {"Burnley":"Burnley","Sunderland":"Sunderland","Leeds": "Leeds","Leicester": "Leicester", "ManchesterCity":"Man City","Liverpool":"Liverpool","WestHam":"West Ham","Chelsea":"Chelsea","Ipswich":"Ipswitch","Arsenal":"Arsenal","Brentford":"Brentford","CrystalPalace":"Palace","Southampton":"Southampton","Tottenham":"Tottenham","Wolves":"Wolves","AstonVilla":"Villa","Brighton":"Brighton","Fulham":"Fulham","Bournemouth":"Bournemouth","Newcastle":"Newcastle","ManchesterUtd":"Man United","Everton":"Everton","Nottingham":"Forest","Coventry":"Coventry","Hull":"Hull"}


app = Flask(__name__)
app.config.from_object('config.Config')
CORS(app, resources={r"/*": {"origins": [
    "https://premier-league-predictions-2.onrender.com",
    "http://localhost:*",
    "http://127.0.0.1:*",
]}})

app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(days=30)  # app re-logs-in on launch; long-lived so sessions don't expire mid-use
jwt = JWTManager(app)
limiter = Limiter(get_remote_address, app=app, default_limits=["200 per minute"], storage_uri="memory://")
s = URLSafeTimedSerializer(app.config['SECRET_KEY'])

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

_fcm_access_token = None
_fcm_token_expiry = 0

def _get_fcm_access_token():
    """Exchange service-account JSON for a short-lived FCM OAuth2 token. Cached until near-expiry."""
    global _fcm_access_token, _fcm_token_expiry
    if not _pyjwt_available:
        return None
    import time as _time
    if _fcm_access_token and _time.time() < _fcm_token_expiry - 60:
        return _fcm_access_token
    service_json = os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON')
    if not service_json:
        return None
    try:
        creds = json.loads(service_json)
        now = int(_time.time())
        payload = {
            'iss': creds['client_email'],
            'sub': creds['client_email'],
            'aud': 'https://oauth2.googleapis.com/token',
            'iat': now,
            'exp': now + 3600,
            'scope': 'https://www.googleapis.com/auth/firebase.messaging',
        }
        assertion = _pyjwt.encode(payload, creds['private_key'], algorithm='RS256')
        resp = requests.post(
            'https://oauth2.googleapis.com/token',
            data={'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': assertion},
            timeout=10,
        )
        resp.raise_for_status()
        _fcm_access_token = resp.json()['access_token']
        _fcm_token_expiry = now + 3600
        return _fcm_access_token
    except Exception as e:
        logger.warning(f"FCM auth failed: {e}")
        return None

def send_push(token, title, body):
    """Send a push notification to one FCM token via HTTP v1 API. Never raises."""
    if not token:
        return
    access_token = _get_fcm_access_token()
    if not access_token:
        return
    try:
        url = f'https://fcm.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}/messages:send'
        payload = {
            'message': {
                'token': token,
                'notification': {'title': title, 'body': body},
                'android': {'priority': 'high', 'notification': {'sound': 'default', 'channel_id': 'deadlines'}},
                'apns': {'payload': {'aps': {'sound': 'default'}}},
            }
        }
        resp = requests.post(
            url,
            headers={'Authorization': f'Bearer {access_token}', 'Content-Type': 'application/json'},
            json=payload,
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning(f"FCM send failed {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        logger.warning(f"Push failed for token {str(token)[:20]}: {e}")

def _team_display(team_key):
    """Convert internal team key to a readable name."""
    if not team_key:
        return 'your team'
    base = team_key.split('_')[0]
    return TEAM_MAPS_2.get(base, base)

@app.route('/live-fixtures', methods=['GET'])
def live_fixtures():
    gameweek_teams = GameWeekTeams.query.first()
    if not gameweek_teams or not gameweek_teams.round_results:
        return jsonify({"fixtures": []})
    return jsonify({"fixtures": json.loads(gameweek_teams.round_results)})

class GameweekStats(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gameweek = db.Column(db.Integer, nullable=False)
    gold = db.Column(db.Text, nullable=False)      # Store as JSON string
    points = db.Column(db.Text, nullable=False)    # Store as JSON string
    ex_points = db.Column(db.Text, nullable=False)    # Store as JSON string
    goal_difference = db.Column(db.Text, nullable=False)    # Store as JSON string



    def set_gold(self, gold_dict):
        self.gold = json.dumps(gold_dict)

    def get_gold(self):
        return json.loads(self.gold)

    def set_points(self, points_dict):
        self.points = json.dumps(points_dict)

    def get_points(self):
        return json.loads(self.points)
    
    def set_ex_points(self, ex_points_dict):
        self.ex_points = json.dumps(ex_points_dict)

    def get_ex_points(self):
        return json.loads(self.ex_points)
    
class League(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    password_hash = db.Column(db.String(150), nullable=False)
    user_ids = db.Column(db.Text,default='[]')
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def add_user_id(self, user_id):
        if self.user_ids:
            user_ids = json.loads(self.user_ids)
        else:
            user_ids = []

        user_ids += [user_id]
        user_ids = list(set(user_ids))
        self.user_ids = json.dumps(user_ids)
        db.session.commit()

# Initial empty dictionary for game week teams (to be stored in DB)
class GameWeekTeams(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    data = db.Column(db.Text, nullable=False)
    start_time = db.Column(db.TIMESTAMP)
    end_time = db.Column(db.TIMESTAMP)
    round_results = db.Column(db.Text)
    next_start_time = db.Column(db.TIMESTAMP)
    next_start_time_2 = db.Column(db.TIMESTAMP)
    next_start_time_3 = db.Column(db.TIMESTAMP)
    reminder_24h_sent = db.Column(db.Boolean, default=False)
    reminder_1h_sent = db.Column(db.Boolean, default=False)

class PodcastRelease(db.Model):
    __tablename__ = "podcast_release"

    id = db.Column(db.BigInteger, primary_key=True)  # mirrors BIGSERIAL
    episode_id = db.Column(db.Text, unique=True)     # optional: Spotify/Apple GUID, can be NULL but unique if set
    title = db.Column(db.Text, nullable=False)
    url = db.Column(db.Text)
    published_at = db.Column(db.TIMESTAMP(timezone=True), nullable=False)
    created_at = db.Column(db.TIMESTAMP(timezone=True), nullable=False)


    def __repr__(self) -> str:
        return f"<PodcastRelease id={self.id} title={self.title!r} published_at={self.published_at}>"

    def to_dict(self) -> dict:
        # ISO-8601 with Z if UTC
        iso = None
        if self.published_at is not None:
            iso = self.published_at.replace(microsecond=0).isoformat()
            # normalize to Z if UTC offset is +00:00
            if iso.endswith("+00:00"):
                iso = iso[:-6] + "Z"
        return {
            "id": self.id,
            "episode_id": self.episode_id,
            "title": self.title,
            "url": self.url,
            "published_at": iso,
            "created_at": self.created_at.replace(microsecond=0).isoformat() if self.created_at else None,
        }

# User model
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    email = db.Column(db.String(100), unique=True)
    password_hash = db.Column(db.String(150), nullable=False)
    score = db.Column(db.Float, default=0.0)
    gold = db.Column(db.Integer, default=400)
    team_choice = db.Column(db.String(50))  # Nullable by default, starts as None
    locked_team_choice = db.Column(db.String(50))
    previous_results = db.Column(db.Text)  # JSON string to store previous results
    delayed_matches = db.Column(db.Text) # JSON string for cancelled matches
    league_ids = db.Column(db.Text, default='[]')
    doubleup = db.Column(db.Boolean, default=False)
    doubleupsleft = db.Column(db.Integer, default = 2)
    rank = db.Column(db.Integer, default = 1)
    GD_bonus = db.Column(db.Boolean, default=False)
    GD_bonus_left = db.Column(db.Integer, default = 1)
    gd = db.Column(db.Integer,default = 0)
    handicap_bonus = db.Column(db.Boolean, default=False)
    handicap_bonus_left = db.Column(db.Integer, default = 1)
    fcm_token = db.Column(db.String(500))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def add_previous_result(self, team, score):
        if self.previous_results:
            previous_results_dict = json.loads(self.previous_results)
        else:
            previous_results_dict = {}

        # Add new result
        round_number = len(previous_results_dict) + 1
        previous_results_dict[round_number] = {'team': team, 'score': score}

        # Update and save to database
        self.previous_results = json.dumps(previous_results_dict)
        db.session.commit()

    def add_delayed_matches(self, team, double_jeopardy, gd_bonus, handicap_bonus):
        if self.delayed_matches:
            delayed_matches_list = json.loads(self.delayed_matches)
        else:
            delayed_matches_list = []

        # Add new result
        output = {"team":team,"DJ":double_jeopardy,"GD":gd_bonus, "HB":handicap_bonus}
        if delayed_matches_list is None:
            delayed_matches_list = [output]
        else:
            delayed_matches_list+=[output]

        # Update and save to database
        self.delayed_matches = json.dumps(delayed_matches_list)
        db.session.commit()

    def remove_delayed_matches(self, team):
        if self.delayed_matches:
            delayed_matches_list = json.loads(self.delayed_matches)
        else:
            delayed_matches_list = []

        delayed_matches_list = [d for d in delayed_matches_list if d.get('team') != team]

        self.delayed_matches = json.dumps(delayed_matches_list)
        db.session.commit()

    def add_league_id(self, league_id):
        if self.league_ids:
            league_ids = json.loads(self.league_ids)
        else:
            league_ids = []

        league_ids += [league_id]
        league_ids = list(set(league_ids))
        self.league_ids = json.dumps(league_ids)
        db.session.commit()


def resolve_authorized_user(identifier):
    """Resolve a client-sent 'username' field (which may actually be a username OR
    an email — the app sends back whatever the user originally typed at login,
    including if they logged in with their email) to the User row, and verify it
    matches the JWT identity (always the canonical username). Returns the User on
    success, or None if the identifier doesn't resolve or doesn't match the caller."""
    jwt_identity = get_jwt_identity()
    if not identifier or not jwt_identity:
        return None
    user = User.query.filter(func.lower(User.username) == func.lower(identifier)).first()
    if not user and "@" in identifier:
        user = User.query.filter(func.lower(User.email) == func.lower(identifier)).first()
    if not user or user.username.lower() != jwt_identity.lower():
        return None
    return user


# Admin model
class Admin(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    password_hash = db.Column(db.String(150), nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

# Create all database tables
with app.app_context():
    db.create_all()
    # Add fcm_token to existing User rows (no-op if already present)
    try:
        with db.engine.connect() as _conn:
            _conn.execute(db.text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS fcm_token VARCHAR(500)'))
            _conn.execute(db.text('ALTER TABLE game_week_teams ADD COLUMN IF NOT EXISTS next_start_time_2 TIMESTAMP'))
            _conn.execute(db.text('ALTER TABLE game_week_teams ADD COLUMN IF NOT EXISTS next_start_time_3 TIMESTAMP'))
            _conn.execute(db.text('ALTER TABLE game_week_teams ADD COLUMN IF NOT EXISTS reminder_24h_sent BOOLEAN DEFAULT FALSE'))
            _conn.execute(db.text('ALTER TABLE game_week_teams ADD COLUMN IF NOT EXISTS reminder_1h_sent BOOLEAN DEFAULT FALSE'))
            _conn.commit()
    except Exception:
        pass

@login_manager.user_loader
def load_user(user_id):
    # Check if user is an Admin
    user = User.query.get(int(user_id))
    if user:
        return user
    else:
        return Admin.query.get(int(user_id))


def add_results_to_gameweek(results):
    gameweek_teams = GameWeekTeams.query.first()

    if gameweek_teams:
        # Assuming there's a column named `results_json` to store JSON data
        gameweek_teams.round_results = json.dumps(results)  # Convert Python dict to JSON string
        db.session.commit()  # Save changes to the database
    else:
        print("No GameWeekTeams entry found.")


# Function to update game week teams in DB
def update_gameweek_teams(data, start_gameweek, end_gameweek, next_start_gameweek):
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams:
        gameweek_teams.data = json.dumps(data)
        gameweek_teams.start_time = start_gameweek
        gameweek_teams.reminder_24h_sent = False  # new gameweek → re-arm reminders
        gameweek_teams.reminder_1h_sent = False
        if end_gameweek is not None:
            gameweek_teams.end_time = end_gameweek
        if next_start_gameweek is not None:
            gameweek_teams.next_start_time = next_start_gameweek
    else:
        if end_gameweek is not None:
            new_gameweek_teams = GameWeekTeams(data=json.dumps(data),start_time = start_gameweek, end_time = end_gameweek, next_start_time = next_start_gameweek)
        else:
            new_gameweek_teams = GameWeekTeams(data=json.dumps(data),start_time = start_gameweek, end_time = end_gameweek, next_start_time = next_start_gameweek)
        db.session.add(new_gameweek_teams)
    db.session.commit()

# Function to read current game week teams from D
def read_current_gameweek_teams():
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams:
        if gameweek_teams.data is None:
            return {}
        else:
            return json.loads(gameweek_teams.data)
    else:
        return {}

def give_gold(amount):
    users = User.query.all()
    for user in users:
        user.gold += amount

def lock_team_choices():
    teams = read_current_gameweek_teams()
    user_ids = [u.id for u in User.query.all()]
    for uid in user_ids:
        # Row-level lock prevents concurrent gold deduction race
        user = User.query.with_for_update().get(uid)
        if user is None:
            continue
        if user.team_choice is not None:
            cost = teams.get(user.team_choice, 0)
            if cost > 0 and user.gold >= cost:
                user.gold -= cost
                user.locked_team_choice = user.team_choice
                if user.doubleup and user.doubleupsleft > 0:
                    if user.gold >= cost:
                        user.gold -= cost
                    else:
                        user.doubleup = False
                else:
                    user.doubleup = False
            else:
                user.locked_team_choice = None
        else:
            user.locked_team_choice = ''
            user.gold = max(0, user.gold - 1)  # no-pick penalty, never below 0
        user.team_choice = None
        db.session.flush()
    db.session.commit()

    new_time = datetime.utcnow() + timedelta(days=100)
    teams = {}
    update_gameweek_teams(teams, new_time, None, None)

def points_from_GD(GD):
    if GD>0:
        score_for_round = 3
    elif GD<0:
        score_for_round = 0
    else:
        score_for_round = 1
    return score_for_round

# Function to update scores and reset team choices
def update_scores():
    admin = User.query.filter_by(username='admin').first()
    if admin.previous_results is None:
        current_round = 1
    else:
        if admin.delayed_matches is not None:
            current_round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches))
        else:
            current_round = len(json.loads(admin.previous_results)) +1

    winner_scores = get_results()
    round_scores = get_round_scores(current_round)
    if not winner_scores or not round_scores:
        raise RuntimeError(f"no results scraped for round {current_round}; refusing to score")
    b = {REVERSE_TEAM_MAPS.get(i['team1'], i['team1']):(points_from_GD(i['score1']-i['score2'])) for i in round_scores}
    c = {REVERSE_TEAM_MAPS.get(i['team2'], i['team2']):(points_from_GD(i['score2']-i['score1'])) for i in round_scores}
    scores_for_db = {**c,**b}

    # Per-team goal difference for this round (same keying as points), so the stat is actually stored
    gd_b = {REVERSE_TEAM_MAPS.get(i['team1'], i['team1']):(i['score1']-i['score2']) for i in round_scores}
    gd_c = {REVERSE_TEAM_MAPS.get(i['team2'], i['team2']):(i['score2']-i['score1']) for i in round_scores}
    gd_for_db = {**gd_c, **gd_b}
    # Find the most recent GameweekStats row with empty points
    row = GameweekStats.query.filter_by(points='{}').order_by(GameweekStats.id.desc()).first()
    if row:
        row.points = json.dumps(scores_for_db)
        row.goal_difference = json.dumps(gd_for_db)

        db.session.commit()
    else:
        print("No row found with empty points.")

    push_queue = []  # (fcm_token, title, body)
    users = User.query.all()
    for user in users:
        print (user,11111111)
        ###ADD Previous delayed_matches
        if user.delayed_matches is not None:
            a = json.loads(user.delayed_matches)
            if a is not None:
                for match_dict in json.loads(user.delayed_matches):
                    if match_dict is not None:
                        match = match_dict['team']
                        double_jepordy = match_dict['DJ']
                        gd_bonus = match_dict['GD']
                        handicap_bonus = match_dict['HB']
                        score_for_round = None 

                        if match in winner_scores:
                            GD = winner_scores[match]
                            if handicap_bonus:
                                score_for_round = points_from_GD(GD+2)
                            else:
                                score_for_round = points_from_GD(GD)
                            if double_jepordy:
                                score_for_round +=points_from_GD(GD)
                            if gd_bonus:
                                score_for_round += GD
                            if match[0:3] == 'Lei':  
                                score_for_round += 0.1 
                        if score_for_round is not None:
                            user.score += score_for_round
                            user.score = round(user.score, 1)
                            user.add_previous_result(match, score_for_round)
                            user.remove_delayed_matches(match)
                            user.gd += GD

        ###Add current round
        score_for_round = None 
        if user.locked_team_choice in winner_scores:
            GD = winner_scores[user.locked_team_choice]
            if user.handicap_bonus and user.handicap_bonus_left > 0.5:
                score_for_round = points_from_GD(GD + 2)
                user.handicap_bonus_left -=1
                user.handicap_bonus = False
            else:
                score_for_round = points_from_GD(GD)
            if user.doubleup and user.doubleupsleft > 0.5:
                score_for_round +=points_from_GD(GD)
                user.doubleupsleft -= 1          
                user.doubleup = False  
            if user.GD_bonus and user.GD_bonus_left > 0.5:
                score_for_round += GD
                user.GD_bonus_left -= 1
                user.GD_bonus = False
            if user.locked_team_choice[0:3] == 'Lei':
                score_for_round += 0.1
        elif user.locked_team_choice == '':
            score_for_round = 0

            GD = 0
        else:
            score_for_round = None
        if score_for_round is not None:
            user.score += score_for_round
            user.gd += GD
            user.score = round(user.score, 1)
            user.add_previous_result(user.locked_team_choice, score_for_round)
            if user.username != 'admin' and user.fcm_token:
                team_name = _team_display(user.locked_team_choice)
                if score_for_round >= 3:
                    push_queue.append((user.fcm_token, f'GW{current_round} Result 🏆', f'{team_name} won! +{score_for_round}pts'))
                elif score_for_round >= 1:
                    push_queue.append((user.fcm_token, f'GW{current_round} Result ⚖️', f'{team_name} drew. +{score_for_round}pt'))
                else:
                    push_queue.append((user.fcm_token, f'GW{current_round} Result', f'{team_name} lost. 0pts this week'))
        elif user.locked_team_choice is not None:
            use_dj = bool(user.doubleup and user.doubleupsleft > 0.5)
            use_gd = bool(user.GD_bonus and user.GD_bonus_left > 0.5)
            use_hc = bool(user.handicap_bonus and user.handicap_bonus_left > 0.5)
            if use_dj:
                user.doubleupsleft -= 1
            if use_gd:
                user.GD_bonus_left -= 1
            if use_hc:
                user.handicap_bonus_left -= 1
            user.add_delayed_matches(user.locked_team_choice, use_dj, use_gd, use_hc)
            user.doubleup = False
            user.GD_bonus = False
            user.handicap_bonus = False
        elif user.username != 'admin' and user.fcm_token:
            push_queue.append((user.fcm_token, f'GW{current_round} Results 📊', 'Scores are in — check your result!'))
        user.team_choice = None
        user.locked_team_choice = None
    db.session.commit()

    for token, title, body in push_queue:
        send_push(token, title, body)

# Routes
@app.route('/')
@login_required
def index():
    if current_user.username == 'admin':
        return redirect(url_for('admin'))
    else:
        return redirect(url_for('home', username=current_user.username))

@app.route('/home/<username>')
@login_required
def home(username):
    user = User.query.filter_by(username=username).first()
    admin = User.query.filter_by(username='admin').first()
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 

    teams = read_current_gameweek_teams()
    teams_new_string = {}
    for key,value in teams.items():
        teams_new_string[transform_match_string(key)] = value
    if teams is None:
        teams = {}
    return render_template('home.html', username=username, score=user.score, gold=user.gold, team_choice=transform_match_string(user.team_choice),locked_team_choice= transform_match_string(user.locked_team_choice), teams=teams_new_string, round = round, doubleup = user.doubleup, doubleupsleft = user.doubleupsleft, gdbonus = user.GD_bonus, gdbonusleft = user.GD_bonus_left)

@app.route('/choose_team', methods=['POST'])
@login_required
def choose_team():
    transformed_team_name = request.form.get('team')
    team_name = inverse_transform_match_string(transformed_team_name)
    if team_name:
        user = current_user

        # Get game week teams
        teams = read_current_gameweek_teams()

        # Check if selected team exists and user has enough gold
        if team_name in teams and user.gold >= teams[team_name]:
            # Return gold from previous pick if changing team choice

            # Update user's team choice and deduct gold for new choice
            user.team_choice = team_name
            db.session.commit()
            flash(f'Team {team_name} chosen successfully. Gold deducted: {teams[team_name]}', 'success')
        else:
            flash('Invalid team selection or not enough gold.', 'error')

    return redirect(url_for('home', username=current_user.username))

@app.route('/update_doubleup', methods=['POST'])
@login_required
def update_doubleup():
    # Retrieve data from the request
    doubleup_state = request.json.get('doubleup')
    
    # Assuming current_user is logged in
    current_user.doubleup = bool(doubleup_state) and current_user.doubleupsleft > 0
    
    # Save to the database
    db.session.commit()
    return jsonify({"success": True, "doubleup": current_user.doubleup})

@app.route('/update_gdbonus', methods=['POST'])
@login_required
def update_gdbonus():
    # Retrieve data from the request
    gdbonus_state = request.json.get('gdbonus')
    
    # Assuming current_user is logged in
    current_user.GD_bonus = bool(gdbonus_state) and current_user.GD_bonus_left > 0
    
    # Save to the database
    db.session.commit()
    return jsonify({"success": True, "gdbonus": current_user.GD_bonus})


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']

        if User.query.filter_by(username=username).first() or Admin.query.filter_by(username=username).first():
            flash('Username already exists. Please choose a different one.', 'error')
            return redirect(url_for('signup'))

        new_user = User(username=username)
        new_user.set_password(password)
        db.session.add(new_user)
        db.session.commit()

        flash('Account created successfully! Please log in.', 'success')
        return redirect(url_for('login'))

    return render_template('signup.html')

@app.route('/keep-alive')
def keep_alive():

    gameweek_teams = GameWeekTeams.query.first()
    if not gameweek_teams:
        return "I'm alive!", 200

    if gameweek_teams.start_time is None:
        # Previous round is already scored; only (re)try generating the next one, never re-score.
        try:
            if generate_teams_auto():
                return "generated teams", 200
        except Exception as e:
            logger.error(f"keep-alive team generation retry failed: {e}", exc_info=True)
            db.session.rollback()
        return "waiting for next round's odds", 200

    start_time = gameweek_teams.start_time
    end_time = gameweek_teams.end_time
    deadline = start_time   # picks lock exactly at kickoff
    reminder_24h = deadline - pd.Timedelta(hours=24)
    reminder_1h  = deadline - pd.Timedelta(hours=1)
    now = datetime.utcnow()

    if now > end_time:
        row = GameWeekTeams.query.first()
        if not row:
            return "I'm alive!", 200
        original_end = row.end_time
        # Claim the round by pushing end_time out — guards against a concurrent /keep-alive
        # double-scoring. Restored below if scoring fails, so a transient error retries
        # next poll instead of silently skipping the round forever.
        row.end_time = datetime.utcnow() + timedelta(days=100)
        db.session.commit()
        try:
            logger.info("End time passed — updating scores and generating new teams")
            update_scores()
        except Exception as e:
            logger.error(f"keep-alive score update failed: {e}", exc_info=True)
            db.session.rollback()
            r = GameWeekTeams.query.first()
            if r:
                r.end_time = original_end
                db.session.commit()
            return f"failed updating scores: {e}", 500
        try:
            generate_teams_auto()
        except Exception as e:
            # Scores are committed — restoring end_time here would double-score the round.
            logger.error(f"keep-alive team generation failed: {e}", exc_info=True)
            db.session.rollback()
            r = GameWeekTeams.query.first()
            if r:
                r.start_time = None
                db.session.commit()
        return "updated scores",200

    if now > deadline:
        row = GameWeekTeams.query.first()
        if not row:
            return "I'm alive!", 200
        original_start = row.start_time
        # Claim the round immediately — guards against a concurrent /keep-alive
        # double-locking while the per-user loop below is still running. This is
        # what caused a real incident: a second call landed mid-loop, saw
        # team_choice already cleared to None by the first pass for every user,
        # and wiped everyone's locked_team_choice back to '' as if nobody picked.
        row.start_time = datetime.utcnow() + timedelta(days=100)
        db.session.commit()
        try:
            logger.info("Lock window reached — locking team choices")
            lock_team_choices()
            return "team choices locked", 200
        except Exception as e:
            logger.error(f"keep-alive lock failed: {e}", exc_info=True)
            db.session.rollback()
            r = GameWeekTeams.query.first()
            if r:
                r.start_time = original_start
                db.session.commit()
            return f"failed locking teams: {e}", 500

    # Fire each reminder once, anywhere in its window — robust to ping cadence, no double-sends.
    if reminder_24h <= now < reminder_1h and not gameweek_teams.reminder_24h_sent:
        count = sent_reminder_email()
        gameweek_teams.reminder_24h_sent = True
        db.session.commit()
        return f"{count} reminders sent (24h)!", 200

    if reminder_1h <= now < deadline and not gameweek_teams.reminder_1h_sent:
        count = _send_1h_push_reminders()
        gameweek_teams.reminder_1h_sent = True
        db.session.commit()
        return f"{count} push reminders sent (1h)!", 200

    admin = User.query.filter_by(username='admin').first()
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 
    try:
        results = get_round_scores(round)
        if results:
            add_results_to_gameweek(results)
            logger.info(f"Updated live results for round {round}: {len(results)} fixtures")
    except Exception as e:
        logger.warning(f"Failed to fetch live results for round {round}: {e}")

    return "I'm alive!", 200

def sent_reminder_email():
    count = 0
    users = User.query.all()
    for user in users:
        print (user.username)
        if user.team_choice is not None:
            continue
        if user.username == 'admin':
            continue
        if user.email is not None:
            body = f"""Hello {user.username},
                Reminder that teams will be locked in approximately 23 hours, please choose your team,
                https://premier-league-predictions-2.onrender.com/
                Not sure who to pick? Have a look at our experts Golden Three picks https://goldenpicksdotblog.wordpress.com/
                Best regards
                The Golden Picks team."""
            send_email(os.environ['GMAIL_ADDRESS'], os.environ['GMAIL_APP_PASSWORD'], user.email, "Golden Picks Reminder", body)
            count += 1
        if user.fcm_token:
            send_push(user.fcm_token, 'Golden Picks ⏰', 'Deadline in 24 hours — pick your team!')
    return count

def _send_1h_push_reminders():
    count = 0
    for user in User.query.filter(User.team_choice == None, User.username != 'admin', User.fcm_token != None).all():
        send_push(user.fcm_token, 'Golden Picks ⏰', '1 hour left — pick your team now!')
        count += 1
    return count
        




@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Logged out successfully.', 'success')
    return redirect(url_for('index'))



@app.route('/admin')
@login_required
def admin():
    if current_user.username == 'admin':
        return render_template('admin.html')
    else:
        flash('Unauthorized access.', 'error')
        return redirect(url_for('index'))




@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute")
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']

        user = User.query.filter_by(username=username).first()
        admin = Admin.query.filter_by(username=username).first()

        if user and user.check_password(password):
            login_user(user)
            flash('Logged in successfully.', 'success')
            if username == 'admin':
                return redirect(url_for('admin'))
            else:
                return redirect(url_for('home', username=username))  # Redirect to home page with username
        elif admin and admin.check_password(password):
            login_user(admin)
            flash('Logged in as admin.', 'success')
            return redirect(url_for('admin'))
        else:
            flash('Incorrect username or password.', 'error')

    return render_template('login.html')




@app.route('/previous_results/<username>')
@login_required
def previous_results(username):
    user = User.query.filter_by(username=username).first()
    if not user:
        flash('User not found.', 'error')
        return redirect(url_for('home', username=current_user.username))

    previous_results_dict = json.loads(user.previous_results or '{}')

    return render_template('previous_results.html', username=username, previous_results=previous_results_dict)

@app.route('/join_league', methods=['POST'])
@login_required
def join_league():
    league_name = request.form['league_name']
    password = request.form['league_password']
    
    league = League.query.filter_by(name=league_name).first()
    
    if league and league.check_password(password):
        user_ids = json.loads(league.user_ids)
        if current_user.id not in user_ids:
            current_user.add_league_id(league.id)
            league.add_user_id(current_user.id)
            db.session.commit()
            flash('Successfully joined the league!', 'success')
        else:
            flash('You are already a member of this league.', 'info')
    else:
        flash('Invalid league name or password.', 'error')
    
    return redirect(url_for('home', username=current_user.username))

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        email = request.form['email']

        # Check if the username already exists
        if User.query.filter_by(username=username).first() or User.query.filter_by(email=email).first():
            flash('Username already exists. Please choose a different one.', 'error')
            return redirect(url_for('login'))

        # Create a new user
        else:
            new_user = User(username=username, email=email)
            new_user.set_password(password)
            db.session.add(new_user)
            db.session.commit()

            flash('Account created successfully! Please log in.', 'success')
            return redirect(url_for('login'))

    return render_template('register.html')

def _store_next_start_times(current_round):
    """Cache the start times of the next 3 gameweeks on the gameweek row so the app
    can schedule reminders without re-scraping (works even before odds are posted)."""
    gw = GameWeekTeams.query.first()
    if not gw:
        return
    gw.next_start_time   = get_round_start_time(current_round + 1)
    gw.next_start_time_2 = get_round_start_time(current_round + 2)
    gw.next_start_time_3 = get_round_start_time(current_round + 3)
    db.session.commit()

def generate_teams_auto():
    """Returns False when the round's odds aren't scrapeable yet; the gameweek row is then left
    with start_time NULL so /keep-alive retries generation on later polls."""
    current_user = User.query.filter_by(username='admin').first()
    if current_user.previous_results is None:
        round = 1
    elif current_user.delayed_matches is None:
        round = len(json.loads(current_user.previous_results)) + 1
    else:
        round = len(json.loads(current_user.previous_results)) +len(json.loads(current_user.delayed_matches)) 

    new_teams,exp_points, start_gameweek, end_gameweek = get_gameweek_teams(round)
    if not new_teams or start_gameweek is None:
        logger.warning(f"No teams scraped for round {round} yet — will retry on next keep-alive")
        gw = GameWeekTeams.query.first()
        if gw:
            gw.data = json.dumps({})
            gw.start_time = None
            db.session.commit()
        return False

    teams_for_db = {key.split('_')[0]:value for key,value in new_teams.items()}
    ex_points_for_db = {key.split('_')[0]:value for key,value in exp_points.items()}

    update_gameweek_teams(new_teams, start_gameweek, end_gameweek, None)
    _store_next_start_times(round)
    stats = GameweekStats.query.filter_by(gameweek=round).first()
    if stats is None:
        stats = GameweekStats(gameweek=round, points=json.dumps({}), goal_difference=json.dumps({}))
        db.session.add(stats)
    stats.gold = json.dumps(teams_for_db)
    stats.ex_points = json.dumps(ex_points_for_db)
    db.session.commit()
    users = User.query.all()
    for user in users:
        user.team_choice = None
    db.session.commit()
    return True
    
@app.route('/generate_teams', methods=['POST'])
@login_required
def generate_teams():
    if current_user.username == 'admin':
        if generate_teams_auto():
            flash('New teams generated successfully.', 'success')
        else:
            flash('No odds available for the next round yet; keep-alive will retry.', 'error')
    else:
        flash('Unauthorized access.', 'error')

    return redirect(url_for('admin'))

@app.route('/update_scores', methods=['POST'])
@login_required
def update_scores_route():
    if current_user.username == 'admin':
        update_scores()
        flash('Scores updated successfully.', 'success')
    else:
        flash('Unauthorized access.', 'error')

    return redirect(url_for('admin'))

@app.route('/lock_team_choices', methods=['POST'])
@login_required
def lock_team_choices_route():
    if current_user.username == 'admin':
        gw = GameWeekTeams.query.first()
        if gw and gw.start_time and gw.start_time > datetime.utcnow() + timedelta(days=50):
            flash('Teams are already locked for this round; not locking again.', 'error')
        else:
            lock_team_choices()
            flash('Team choices locked successfully.', 'success')
    else:
        flash('Unauthorized access.', 'error')

    return redirect(url_for('admin'))

@app.route('/show_league_scores/<league_id>')
@login_required
def show_league_scores(league_id):
    league = League.query.filter_by(id = league_id).first()
    user_ids = json.loads(league.user_ids)
    print (user_ids, type(user_ids))
    users = [User.query.get(user_id) for user_id in user_ids]
    print (users)
    return render_template('scores.html', users=users)



@app.route('/show_scores')
@login_required
def show_scores():
    users = User.query.all()  # Fetch all users
    print (type(users[0]))
    return render_template('scores.html', users=users)

@app.route('/show_leagues/<username>')
@login_required
def show_leagues(username):

    user = User.query.filter_by(username=username).first()
    if not user:
        flash('User not found.', 'error')
        return redirect(url_for('home', username=current_user.username))

    leagues = json.loads(user.league_ids)
    return render_template('user_leagues.html',username=username,league_ids = leagues)

@app.route('/create_league', methods=['POST'])
@login_required
def create_league():
    if current_user.username != 'admin':
        flash('Unauthorized access.', 'error')
        return redirect(url_for('index'))

    league_name = request.form.get('league_name')
    league_password = request.form.get('league_password')

    if League.query.filter_by(name=league_name).first():
        flash('League name already exists. Please choose a different name.', 'error')
        return redirect(url_for('admin'))

    new_league = League(name=league_name)
    new_league.set_password(league_password)
    db.session.add(new_league)
    db.session.commit()

    flash('League created successfully!', 'success')
    return redirect(url_for('admin'))


@app.route('/registerIOS', methods=['POST'])
@limiter.limit("5 per minute")
def registerIOS():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    email = data.get('email')

    # Check if the username already exists (case-insensitive)
    if User.query.filter(func.lower(User.username) == func.lower(username)).first() or User.query.filter(func.lower(User.email) == func.lower(email)).first():
        return jsonify({"msg": "Username or email already used. \n Please choose a different one."}), 401


    # Create a new user
    else:
        new_user = User(username=username, email=email)
        new_user.set_password(password)
        db.session.add(new_user)
        db.session.commit()

        flash('Account created successfully! Please log in.', 'success')
        return jsonify({"msg": "User successfully registered, please log in."}), 200

@app.route('/save_fcm_tokenIOS', methods=['POST'])
@jwt_required()
def save_fcm_token():
    data = request.get_json() or {}
    username = data.get('username') or get_jwt_identity()
    token = data.get('fcm_token')
    if not username or not token:
        return jsonify({'msg': 'username and fcm_token required'}), 400
    user = User.query.filter(func.lower(User.username) == func.lower(username)).first()
    if not user:
        return jsonify({'msg': 'User not found'}), 404
    user.fcm_token = token
    db.session.commit()
    return jsonify({'ok': True}), 200

@app.route('/createleagueIOS', methods=['POST'])
@jwt_required()
def createleagueIOS():
    data = request.json
    username = data.get('username')
    current_user = resolve_authorized_user(username)
    if not current_user:
        return jsonify({"msg": "Unauthorized"}), 403

    league_name = data.get('leaguename')
    password = data.get('password')
    # Check if the username already exists
    if League.query.filter_by(name = league_name).first():
        return jsonify({"msg": "League name already used. \n Please choose a different one."}), 401


    # Create a new user
    else:
        new_league = League(name=league_name)
        new_league.set_password(password)
        new_league.add_user_id(current_user.id)
        db.session.add(new_league)
        db.session.commit()
        new_league = League.query.filter_by(name=league_name).first()
        current_user.add_league_id(new_league.id)
        db.session.commit()




        flash('Account created successfully! Please log in.', 'success')
        return jsonify({"msg": "League successfully created."}), 200



@app.route('/loginIOS', methods=['POST'])
@limiter.limit("10 per minute")
def loginIOS():
    data = request.json
    identifier = data.get('username')
    password = data.get('password')
    admin = User.query.filter_by(username="admin").first()
    teams = read_current_gameweek_teams()
    teams_new_string = {}

    # First, try to find user by username (case-insensitive)
    user = User.query.filter(func.lower(User.username) == func.lower(identifier)).first() if identifier else None
    # If not found and identifier contains '@', try as email
    if not user and identifier and "@" in identifier:
        user = User.query.filter(func.lower(User.email) == func.lower(identifier)).first()

    # No user found
    if not user:
        return jsonify({"msg": "Invalid username"}), 401

    # User found but password is wrong
    if not user.check_password(password):
        return jsonify({"msg": "Invalid password"}), 401

    # Build teams_new_string as before
    if user.doubleup:
        for key, value in teams.items():
            teams_new_string[transform_match_string(key)] = 2 * value
    else:
        for key, value in teams.items():
            teams_new_string[transform_match_string(key)] = value

    # Calculate round as before
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) + len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) + 1

    # Prepare token and response as before
    token = create_access_token(identity=user.username)

    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''

    gameweek_teams = GameWeekTeams.query.first()
    deadline = str(gameweek_teams.start_time) if gameweek_teams else ""
    deadline_utc = ""
    end_time_utc = ""
    if gameweek_teams:
        if gameweek_teams.start_time:
            # +30min compensates for the Flutter app's own stale "lock is 30min before
            # this" assumption (welcome_view.dart _checkDeadlineExpiry/_formatDeadline),
            # which pre-dates today's fix making the real deadline = exact kickoff.
            # Remove this offset once an app update ships without that assumption.
            deadline_utc = (gameweek_teams.start_time + timedelta(minutes=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
        if gameweek_teams.end_time:
            end_time_utc = gameweek_teams.end_time.strftime('%Y-%m-%dT%H:%M:%SZ')

    return jsonify({
        'access_token': token,
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string,
        'doubleup': user.doubleup,
        'doubleupsleft': user.doubleupsleft,
        'goal_difference': user.gd,
        'gd_bonus': user.GD_bonus,
        'gd_bonusleft': user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left':user.handicap_bonus_left,
        'deadline': deadline,
        'deadline_utc': deadline_utc,
        'end_time_utc': end_time_utc,
        'rank': User.query.filter(User.score > user.score).count() + 1,
        'total_users': User.query.count(),
    }), 200


@app.route('/refreshIOS', methods=['POST'])
@jwt_required()
def refreshIOS():
    # Lightweight dashboard refresh for the authenticated user (no re-login / no new token)
    user = User.query.filter_by(username=get_jwt_identity()).first()
    if not user:
        return jsonify({"msg": "User not found"}), 404
    admin = User.query.filter_by(username='admin').first()

    teams = read_current_gameweek_teams()
    mult = 2 if user.doubleup else 1
    teams_new_string = {transform_match_string(k): mult * v for k, v in teams.items()}

    if admin is None or admin.previous_results is None:
        round = 1
    elif admin.delayed_matches is not None:
        round = len(json.loads(admin.previous_results)) + len(json.loads(admin.delayed_matches))
    else:
        round = len(json.loads(admin.previous_results)) + 1

    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''

    gameweek_teams = GameWeekTeams.query.first()
    deadline = str(gameweek_teams.start_time) if gameweek_teams else ""
    deadline_utc = ""
    end_time_utc = ""
    if gameweek_teams:
        if gameweek_teams.start_time:
            # +30min compensates for the Flutter app's own stale "lock is 30min before
            # this" assumption (welcome_view.dart _checkDeadlineExpiry/_formatDeadline),
            # which pre-dates today's fix making the real deadline = exact kickoff.
            # Remove this offset once an app update ships without that assumption.
            deadline_utc = (gameweek_teams.start_time + timedelta(minutes=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
        if gameweek_teams.end_time:
            end_time_utc = gameweek_teams.end_time.strftime('%Y-%m-%dT%H:%M:%SZ')

    return jsonify({
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string,
        'doubleup': user.doubleup,
        'doubleupsleft': user.doubleupsleft,
        'goal_difference': user.gd,
        'gd_bonus': user.GD_bonus,
        'gd_bonusleft': user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left': user.handicap_bonus_left,
        'deadline': deadline,
        'deadline_utc': deadline_utc,
        'end_time_utc': end_time_utc,
        'rank': User.query.filter(User.score > user.score).count() + 1,
        'total_users': User.query.count(),
    }), 200


@app.route('/choose_teamIOS', methods=['POST'])
@jwt_required()
def choose_teamIOS():
    data = request.json
    transformed_team_name = data.get('team_name')
    username = data.get('username')

    user = resolve_authorized_user(username)
    if not user:
        return jsonify({"msg": "Unauthorized"}), 403

    admin = User.query.filter_by(username="admin").first()

    # Deadline enforcement — reject picks after lock window (30 min before start)
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams and gameweek_teams.start_time:
        lock_window = gameweek_teams.start_time  # picks lock exactly at kickoff
        if datetime.utcnow() > lock_window:
            return jsonify({"msg": "Deadline has passed. Picks are locked.", "deadline_passed": True}), 403

    if transformed_team_name == None or transformed_team_name == '':
        return jsonify({"msg": "team not selected"}), 401

    team_name = inverse_transform_match_string(transformed_team_name)

        # Get game week teams
    teams = read_current_gameweek_teams()

        # Check if selected team exists and user has enough gold
    if team_name in teams and user.gold >= teams[team_name]:
        # Return gold from previous pick if changing team choice

        # Update user's team choice and deduct gold for new choice
        user.team_choice = team_name
        db.session.commit()
    else:
        return jsonify({"msg": "Not enough gold"}), 401



    teams_new_string = {}
    if user.doubleup:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = 2*value
    else:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = value
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 
    
    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''
    return jsonify({
        'access_token': "",
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string, 
        'doubleup':user.doubleup,
        'doubleupsleft':user.doubleupsleft,
        "goal_difference": user.gd,
        'gd_bonus':user.GD_bonus,
        'gd_bonusleft':user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left':user.handicap_bonus_left
    }), 200




@app.route('/gd_bonusIOS', methods=['POST'])
@jwt_required()
def gd_bonusIOS():
    data = request.json
    username = data.get('username')
    user = resolve_authorized_user(username)
    if not user:
        return jsonify({"msg": "Unauthorized"}), 403
    gd_bonus = data.get('gd_bonus')
    admin = User.query.filter_by(username="admin").first()

    # Deadline enforcement
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams and gameweek_teams.start_time:
        lock_window = gameweek_teams.start_time  # picks lock exactly at kickoff
        if datetime.utcnow() > lock_window:
            return jsonify({"msg": "Deadline has passed. Picks are locked.", "deadline_passed": True}), 403

    user.GD_bonus = bool(gd_bonus) and user.GD_bonus_left > 0
    db.session.commit()
        # Get game week teams
    teams = read_current_gameweek_teams()
    teams_new_string = {}
    if user.doubleup:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = 2*value
    else:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = value
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 
    
    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''
    return jsonify({
        'access_token': "",
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string, 
        'doubleup':user.doubleup,
        'doubleupsleft':user.doubleupsleft,
        "goal_difference": user.gd,
        'gd_bonus':user.GD_bonus,
        'gd_bonusleft':user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left':user.handicap_bonus_left
    }), 200



@app.route('/podcast/latest', methods=['GET'])
def podcast_latest():
    latest = PodcastRelease.query.order_by(PodcastRelease.published_at.desc()).first()
    return jsonify({
        "latest_podcast_date": latest.to_dict()["published_at"] if latest else None
    })

@app.route('/handicap_bonusIOS', methods=['POST'])
@jwt_required()
def handicap_bonusIOS():
    data = request.json
    username = data.get('username')
    user = resolve_authorized_user(username)
    if not user:
        return jsonify({"msg": "Unauthorized"}), 403
    handicap_bonus = data.get('handicap_bonus')
    admin = User.query.filter_by(username="admin").first()

    # Deadline enforcement
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams and gameweek_teams.start_time:
        lock_window = gameweek_teams.start_time  # picks lock exactly at kickoff
        if datetime.utcnow() > lock_window:
            return jsonify({"msg": "Deadline has passed. Picks are locked.", "deadline_passed": True}), 403

    user.handicap_bonus = bool(handicap_bonus) and user.handicap_bonus_left > 0
    db.session.commit()
        # Get game week teams
    teams = read_current_gameweek_teams()
    teams_new_string = {}
    if user.doubleup:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = 2*value
    else:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = value
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 
    
    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''
    return jsonify({
        'access_token': "",
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string, 
        'doubleup':user.doubleup,
        'doubleupsleft':user.doubleupsleft,
        "goal_difference": user.gd,
        'gd_bonus':user.GD_bonus,
        'gd_bonusleft':user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left':user.handicap_bonus_left
    }), 200


@app.route('/doubleupIOS', methods=['POST'])
@jwt_required()
def doubleupOS():
    data = request.json
    username = data.get('username')
    user = resolve_authorized_user(username)
    if not user:
        return jsonify({"msg": "Unauthorized"}), 403
    doubleup = data.get('doubleUp')
    admin = User.query.filter_by(username="admin").first()

    # Deadline enforcement
    gameweek_teams = GameWeekTeams.query.first()
    if gameweek_teams and gameweek_teams.start_time:
        lock_window = gameweek_teams.start_time  # picks lock exactly at kickoff
        if datetime.utcnow() > lock_window:
            return jsonify({"msg": "Deadline has passed. Picks are locked.", "deadline_passed": True}), 403

    user.doubleup = bool(doubleup) and user.doubleupsleft > 0
    db.session.commit()
        # Get game week teams
    teams = read_current_gameweek_teams()
    teams_new_string = {}
    if user.doubleup:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = 2*value
    else:
        for key,value in teams.items():
            teams_new_string[transform_match_string(key)] = value
    if admin.previous_results is None:
        round = 1
    else:
        if admin.delayed_matches is not None:
            round = len(json.loads(admin.previous_results)) +len(json.loads(admin.delayed_matches)) 
        else:
            round = len(json.loads(admin.previous_results)) +1 
    
    presented_team_choice = user.locked_team_choice if user.locked_team_choice else user.team_choice
    presented_team_choice_out = TEAM_MAPS.get(presented_team_choice.split('_')[0], presented_team_choice.split('_')[0]) if presented_team_choice else ''
    return jsonify({
        'access_token': "",
        'username': user.username,
        'score': user.score,
        'gold': user.gold,
        'team_choice': presented_team_choice_out,
        'round': round,
        'teams': teams_new_string, 
        'doubleup':user.doubleup,
        'doubleupsleft':user.doubleupsleft,
        "goal_difference": user.gd,
        'gd_bonus':user.GD_bonus,
        'gd_bonusleft':user.GD_bonus_left,
        'handicap_bonus': user.handicap_bonus,
        'handicap_bonus_left':user.handicap_bonus_left
    }), 200


@app.route('/getLeaguesIOS', methods=['POST'])
@jwt_required()
def get_leaguesIOS():
    try:
        # Parse input JSON
        data = request.get_json()
        username = data.get("username")

        # Validate input
        if not username:
            return jsonify({"error": "Username is required"}), 400
        user = resolve_authorized_user(username)
        if not user:
            return jsonify({"error": "Unauthorized"}), 403

        user_leagues = json.loads(user.league_ids)

        user_leagues_str = [str(League.query.get(id).name)  for id in user_leagues]

        print (user_leagues)
        # Add the global "Worldwide" league
        all_leagues = ["Worldwide"] + user_leagues_str

        # Return the list of league
        return jsonify({"leagues": all_leagues}), 200

    except Exception as e:
        # Handle unexpected errors
        return jsonify({"error": str(e)}), 500

@app.route('/unregisterIOS', methods=['POST'])
@jwt_required()
def unregisterIOS():
    try:
        data = request.json
        username = data.get("user")

        if not username:
            return jsonify({"message": "Username is required"}), 400

        user = User.query.filter(func.lower(User.username) == func.lower(username)).first()
        if not user and "@" in username:
            user = User.query.filter(func.lower(User.email) == func.lower(username)).first()
        if not user:
            return jsonify({"message": "User not found"}), 404
        if user.username == 'admin':
            # admin is the round-counter anchor for the whole game — never delete it
            return jsonify({"message": "Cannot delete the admin account"}), 403
        if get_jwt_identity().lower() != user.username.lower():
            return jsonify({"message": "Unauthorized"}), 403

        # Get the list of league IDs this user belongs to
        league_ids = json.loads(user.league_ids) if user.league_ids else []

        for league_id in league_ids:
            league = League.query.get(league_id)
            if league:
                user_ids = json.loads(league.user_ids) if league.user_ids else []
                if user.id in user_ids:
                    user_ids.remove(user.id)
                    league.user_ids = json.dumps(user_ids)
                    db.session.add(league)  # mark league for update

        # Delete the user
        db.session.delete(user)
        db.session.commit()

        return jsonify({"message": f"User '{username}' successfully unregistered and deleted."}), 200

    except Exception as e:
        app.logger.error(f"Error in unregisterIOS: {e}")
        return jsonify({"message": "An internal error occurred"}), 500


@app.route('/update_accountIOS', methods=['POST'])
@jwt_required()
def update_accountIOS():
    try:
        data = request.json
        username = data.get("user")
        current_password = data.get("current_password")
        new_email = data.get("new_email")
        new_password = data.get("new_password")

        if not username or not current_password:
            return jsonify({"message": "Username and current password are required"}), 400

        user = User.query.filter(func.lower(User.username) == func.lower(username)).first()
        if not user and "@" in username:
            user = User.query.filter(func.lower(User.email) == func.lower(username)).first()
        if not user:
            return jsonify({"message": "User not found"}), 404

        if get_jwt_identity().lower() != user.username.lower():
            return jsonify({"message": "Unauthorized"}), 403

        if not user.check_password(current_password):
            return jsonify({"message": "Current password is incorrect"}), 403

        if not new_email and not new_password:
            return jsonify({"message": "Nothing to update"}), 400

        if new_email:
            existing = User.query.filter_by(email=new_email).first()
            if existing and existing.id != user.id:
                return jsonify({"message": "That email is already in use"}), 409
            user.email = new_email

        if new_password:
            if len(new_password) < 6:
                return jsonify({"message": "Password must be at least 6 characters"}), 400
            user.set_password(new_password)

        db.session.commit()

        return jsonify({"message": "Account updated", "email": user.email}), 200

    except Exception as e:
        app.logger.error(f"Error in update_accountIOS: {e}")
        return jsonify({"message": "An internal error occurred"}), 500



@app.route('/get_previous_picksIOS', methods = ['POST'])
@jwt_required()
def get_previous_picksIOS():
    data = request.json
    username = data.get("user")
    user = User.query.filter(func.lower(User.username) == func.lower(username)).first() if username else None
    if not user and username and "@" in username:
        user = User.query.filter(func.lower(User.email) == func.lower(username)).first()
    if not user:
        return jsonify({"msg": "User not found"}), 404
    previous_results_dict = json.loads(user.previous_results or '{}')
    new_results_dict = {}
    for round, round_dict in previous_results_dict.items():
        new_results_dict[round] = {'team':transform_match_string(round_dict['team']),'score':round_dict['score']}

    # Compute live worldwide rank
    total_users = User.query.count()
    rank = User.query.filter(User.score > user.score).count() + 1

    return jsonify({
        "gold": user.gold,
        "score": user.score,
        "dictionary": new_results_dict,
        "username": user.username,
        "goal_difference": user.gd,
        "doubleupsleft": user.doubleupsleft,
        "gd_bonus_left": user.GD_bonus_left,
        "handicap_bonus_left": user.handicap_bonus_left,
        "rank": rank,
        "total_users": total_users,
    })


@app.route('/get_league_detailsIOS', methods=['POST'])
@jwt_required()
def get_league_details():
    data = request.json
    league_name = data.get("league_name")


    page = int(data.get("page", 1))
    per_page = 10  # Number of rows per page
    if league_name == "Worldwide":
        users = User.query.order_by(User.score.desc(), User.gold.desc(), User.id).all()  # Fetch all users
    else:
        # Fetch league from the database
        league = League.query.filter_by(name=league_name).first()
        if not league:
            return jsonify({"error": "League not found"}), 400

        # Fetch users in the league
        user_ids = json.loads(league.user_ids) if league.user_ids else []
        users = User.query.filter(User.id.in_(user_ids)).order_by(User.score.desc(), User.gold.desc(), User.id).all()

    # Prepare the paginated member list
    total_members = len(users)
    total_pages = math.ceil(total_members / per_page)
    start_index = (page - 1) * per_page
    end_index = start_index + per_page

    members = []
    for user in users[start_index:end_index]:
        team_choice = user.locked_team_choice if user.locked_team_choice is not None else ''
        if team_choice != '':
            #transformed_team_choice = transform_match_string(team_choice)
            transformed_team_choice = team_choice.split('_')[0]

            shortened_team_choice = shorten_match_string(transformed_team_choice)

            if user.doubleup:
                shortened_team_choice += '*'
            if user.GD_bonus:
                shortened_team_choice += '+'
            if user.handicap_bonus:
                shortened_team_choice += '-'
        else:
            shortened_team_choice = ''
        members.append({
            "username": user.username,
            "points": round(user.score,1) + user.gold / 1e7,  # sub-display gold tiebreak: the app re-sorts by points, then name
            "gold": user.gold,
            "goal_difference": user.gd,
            "locked_team": shortened_team_choice
        })
    return jsonify({
        "members": members,
        "total_pages": total_pages
    })




def transform_match_string(input_string):
    if input_string is None:
        return None

    parts = input_string.split('_', 2)  # e.g., ["Liverpool", "Chelsea", "H"]
    if len(parts) < 2:
        return input_string

    team1 = parts[0]
    team2 = parts[1]
    suffix = parts[2] if len(parts) == 3 else ""

    if suffix == "H":
        # Home emoji after home team, before "vs"
        return f"{team1} 🏠 vs {team2}"
    elif suffix == "A":
        # Away emoji stays at the end
        return f"{team1} 🌍 vs {team2}"
    else:
        return f"{team1} vs {team2}"



def shorten_match_string(input_str):
    #home,away = input_str.split(' vs ')
    #HorA = input_str[-1]
    try:
        output = TEAM_MAPS[input_str]
    except KeyError:
        output = input_str[0:3]
    return output


def inverse_transform_match_string(transformed_string):
    if transformed_string is None:
        return None

    suffix = ""
    cleaned = transformed_string

    # Detect and remove emojis to set suffix
    if '🏠' in cleaned:
        cleaned = cleaned.replace(' 🏠', '')  # strip home emoji
        suffix = '_H'
    elif '🌍' in cleaned:
        cleaned = cleaned.replace(' 🌍', '')
        suffix = '_A'

    # Replace " vs " with first underscore
    inverse_string = cleaned.replace(' vs ', '_', 1)

    return inverse_string + suffix




def send_email(sender_email, sender_password, receiver_email, subject, body):
    # sender_password is unused — Render blocks outbound SMTP (587/465) entirely,
    # even over IPv4, so mail now goes through SendGrid's HTTPS API instead.
    try:
        response = requests.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={
                "Authorization": f"Bearer {os.environ['SENDGRID_API_KEY']}",
                "Content-Type": "application/json",
            },
            json={
                "personalizations": [{"to": [{"email": receiver_email}]}],
                "from": {"email": sender_email},
                "subject": subject,
                "content": [{"type": "text/plain", "value": body}],
            },
            timeout=20,
        )
        if response.status_code != 202:
            logger.error(f"Email to {receiver_email} failed: SendGrid {response.status_code} {response.text}")
            return False
        return True
    except Exception as e:
        logger.error(f"Email to {receiver_email} failed: {e}")
        return False

@app.route('/fetchNotificationsIOS')
def fetchNotificationsIOS():
    gameweek_teams = GameWeekTeams.query.first()
    if not gameweek_teams:
        return jsonify({"start_time": None, "end_time": None, "next_start_time": None,
                        "current_round": None, "future_gameweeks": []})
    start_time = gameweek_teams.start_time
    if start_time is not None and (start_time - timedelta(days=30)) > datetime.utcnow():
        start_time = None
    end_time = gameweek_teams.end_time
    next_start_time = gameweek_teams.next_start_time

    # Calculate current round
    admin = User.query.filter_by(username="admin").first()
    if admin.previous_results is None:
        current_round = 1
    else:
        if admin.delayed_matches is not None:
            current_round = len(json.loads(admin.previous_results)) + len(json.loads(admin.delayed_matches))
        else:
            current_round = len(json.loads(admin.previous_results)) + 1

    # Next 3 gameweek start times come from cached DB columns (populated when a gameweek is
    # generated), so this endpoint stays fast and reliable instead of re-scraping on every call.
    future_gameweeks = []
    for offset, st in ((1, gameweek_teams.next_start_time),
                       (2, gameweek_teams.next_start_time_2),
                       (3, gameweek_teams.next_start_time_3)):
        if st is not None:
            future_gameweeks.append({
                "round": current_round + offset,
                "start_time": st.isoformat() + "Z"   # mark as UTC so the app parses it correctly
            })

    def _iso(dt):
        return (dt.isoformat() + "Z") if dt is not None else None

    return jsonify({
        "start_time": _iso(start_time),
        "end_time": _iso(end_time),
        "next_start_time": _iso(next_start_time),
        "current_round": current_round,
        "future_gameweeks": future_gameweeks
    })

@app.route('/registerLeagueIOS', methods=['POST'])
@jwt_required()
def register_leagueIOS():
    try:
        data = request.get_json()
        if not data:
            return jsonify({"success": False, "message": "An internal error occurred"}), 500

        league_name = data.get('league_name')
        league_password = data.get('league_password')
        username = data.get('username')
        current_user = resolve_authorized_user(username)
        if not current_user:
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        if not league_name or not league_password:
            return jsonify({"success": False, "message": "League name and password are required"}), 400

        league = League.query.filter_by(name=league_name).first()

        if league and league.check_password(league_password):
            user_ids = json.loads(league.user_ids)
            if current_user.id not in user_ids:
                current_user.add_league_id(league.id)
                league.add_user_id(current_user.id)
                db.session.commit()
                return jsonify({"success": True, "message": "OK"}), 200
            else:
                return jsonify({"success": False, "message": f"User already registered for {league_name}!"}), 200
        else:
            return jsonify({"success": False, "message": "Incorrect league name or password"}), 401

    except Exception as e:
        app.logger.error(f"Error in register_leagueIOS: {e}")
        return jsonify({"success": False, "message": "An internal error occurred"}), 500



@app.route('/send_reset_emailIOS', methods=['POST'])
@limiter.limit("3 per minute")
def send_reset_emailIOS():
    data = request.json
    email = data.get('email')
    user = User.query.filter_by(email=email).first() if email else None

    if user:
        token = s.dumps(email, salt='password-reset-salt')
        reset_url = url_for('reset_password', token=token, _external=True)

        # Send in the background — the SMTP handshake to Gmail can take 2+ minutes,
        # which was blocking the whole request and making the app look dead.
        threading.Thread(
            target=send_email,
            args=(os.environ['GMAIL_ADDRESS'], os.environ['GMAIL_APP_PASSWORD'], user.email,
                  "Premier Leauge Predictions Password Reset",
                  f"Password Reset\n\nClick the link to reset your password: {reset_url}"),
            daemon=True,
        ).start()

    # Always return the same response regardless of whether the email exists (no account enumeration)
    return jsonify({"msg": "If that email is registered, a reset link has been sent."}), 200

@app.route('/deregister', methods=['GET', 'POST'])
def deregister_web():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')

        user = User.query.filter_by(username=username).first()
        if not user or not user.check_password(password):
            return render_template('deregister.html', error="Invalid username or password")
        if user.username == 'admin':
            return render_template('deregister.html', error="Cannot delete the admin account")

        # Perform the same logic as in unregisterIOS
        league_ids = json.loads(user.league_ids) if user.league_ids else []

        for league_id in league_ids:
            league = League.query.get(league_id)
            if league:
                user_ids = json.loads(league.user_ids) if league.user_ids else []
                if user.id in user_ids:
                    user_ids.remove(user.id)
                    league.user_ids = json.dumps(user_ids)
                    db.session.add(league)

        db.session.delete(user)
        db.session.commit()
        return render_template('deregister.html', success="Account successfully deregistered.")

    return render_template('deregister.html')




@app.route('/team_performanceIOS', methods=['GET'])
def team_performanceIOS():
    all_rows = GameweekStats.query.all()
    team_points = {}
    team_gold = {}

    for row in all_rows:
        gold = json.loads(row.gold)
        points = json.loads(row.points)
        if points == {}:
            continue
        for team, g_val in gold.items():
            team_gold[team] = team_gold.get(team, 0) + g_val
        for team, p_val in points.items():
            team_points[team] = team_points.get(team, 0) + p_val

    # Collect all teams
    all_teams = set(team_gold) | set(team_points)
    results = []
    for team in all_teams:
        gold_sum = team_gold.get(team, 0)
        points_sum = team_points.get(team, 0)
        ratio = points_sum / gold_sum if gold_sum else 0
        results.append({
            'team': TEAM_MAPS_2.get(team, team),
            'points': points_sum,
            'gold': gold_sum,
            'ratio': ratio
        })

    # Sort by ratio descending
    results.sort(key=lambda x: x['ratio'], reverse=True)
    return jsonify(results)

# routes_value_picks.py
import ast



def _to_dict(value):
    """Parse dicts stored as JSON or Python-literal strings. Return {} if invalid/empty."""
    if not value:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return {}
        try:
            v = json.loads(s)              # proper JSON
            return v if isinstance(v, dict) else {}
        except Exception:
            try:
                v = ast.literal_eval(s)    # handles single quotes
                return v if isinstance(v, dict) else {}
            except Exception:
                return {}
    return {}

def _row_to_teams(row):
    gold = _to_dict(row.gold)
    ex   = _to_dict(row.ex_points)
    out = []
    for team, g in gold.items():
        try:
            g = float(g) if g is not None else 0.0
        except Exception:
            g = 0.0
        try:
            xp = float(ex.get(team, 0.0))
        except Exception:
            xp = 0.0
        out.append({
            "team": TEAM_MAPS_2.get(team, team),
            "gold": g,
            "expected_points": xp,
            "value": (xp / g) if g > 0 else 0.0
        })
    out.sort(key=lambda t: t["gold"], reverse=True)
    return out

@app.get("/value_picksIOS")
def value_picksIOS():
    """GET ?gameweek=all|latest|<int>"""
    gw_param = request.args.get("gameweek", "latest").strip().lower()

    try:
        if gw_param == "all":
            rows = GameweekStats.query.order_by(GameweekStats.gameweek.asc()).all()
            data = {}
            for r in rows:
                try:
                    data[str(r.gameweek)] = _row_to_teams(r)
                except Exception as e:
                    print(f"[value_picksIOS] skip gw={r.gameweek} id={r.id} err={e} gold={str(r.gold)[:100]} ex={str(r.ex_points)[:100]}")
            return jsonify({"ok": True, "data": data})

        if gw_param == "latest":
            row = (GameweekStats.query.order_by(GameweekStats.gameweek.desc()).first())
        else:
            row = GameweekStats.query.filter_by(gameweek=int(gw_param)).first()

        if not row:
            return jsonify({"ok": True, "data": {"gameweek": None, "teams": []}})

        try:
            teams = _row_to_teams(row)
        except Exception as e:
            print(f"[value_picksIOS] latest parse err gw={row.gameweek} id={row.id} err={e} gold={str(row.gold)[:100]} ex={str(row.ex_points)[:100]}")
            teams = []  # never 500 here

        return jsonify({"ok": True, "data": {"gameweek": row.gameweek, "teams": teams}})
    except Exception as e:
        print(f"[value_picksIOS] unexpected: {e}")
        return jsonify({"ok": False, "error": "internal error"}), 500


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    if request.method == 'GET':
        # Get the token from the query string
        token = request.args.get('token', '')
        
        if not token:
            return jsonify({"msg": "Invalid or missing token."}), 400

        # Decode the token to validate it
        try:
            email = s.loads(token, salt='password-reset-salt', max_age=3600)  # Token valid for 1 hour
        except Exception:
            return jsonify({"msg": "Invalid or expired token."}), 400
        user = User.query.filter_by(email=email).first()
        if not user:

            return jsonify({"msg": "Invalid token."}), 400
        
        # Render the reset password page and pass the token to it
        return render_template('reset_password.html', token=token)

    if request.method == 'POST':
        # Get the token and new password from the form
        token = request.form['token']
        new_password = request.form['password']

        # Decode the token to validate it
        try:
            email = s.loads(token, salt='password-reset-salt', max_age=3600)  # Token valid for 1 hour
        except Exception:
            return jsonify({"msg": "Invalid or expired token."}), 400
        user = User.query.filter_by(email=email).first()

        if not user:
            return jsonify({"msg": "User not found."}), 400

        # Reset the user's password
        user.set_password(new_password)
        db.session.commit()
        return jsonify({"msg":"Password updated"},200)



def generate_reset_token(user):
    """
    Generates a JWT token for password reset.
    :param user: User object containing user details
    :return: Encoded JWT token
    """
    expiration_time = datetime.utcnow() + timedelta(hours=1)  # Token valid for 1 hour
    payload = {
        "user_id": user.id,  # Include the user's ID
        "email": user.email,  # Include the user's email
        "exp": expiration_time  # Expiration time
    }
    token = jwt.encode(payload, app.config['SECRET_KEY'], algorithm="HS256")
    return token

@app.route('/support', methods=['GET'])
def support():
    return render_template('support.html')


if __name__ == '__main__':
    #create_database()
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)



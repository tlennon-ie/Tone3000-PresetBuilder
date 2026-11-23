#!/usr/bin/env python3
"""
t3k.py — TONE3000 preset builder CLI (stdlib only, Python 3.8+).

Builds real .t3kpreset files for the free TONE3000 NAM plugin from a JSON
"recipe" of TONE3000 tone IDs, using the plugin's own on-disk format (JUCE
ValueTree binary stream, magic "T3KB") — verified against the open-source
plugin: https://github.com/tone-3000/tone3000-plugin

Commands
  login                           authenticate with TONE3000 via official OAuth 2.0 PKCE flow or API key
  logout                          remove saved local authentication tokens
  whoami                          display currently authenticated TONE3000 user
  prefs                           view, configure, or sync tone & gear hierarchy preferences
  presets-dir                     print the user preset folder for this OS (and whether it exists)
  search TERM [--gear G] [--n N]  search TONE3000 (gear: amp, amp-cab, cab, pedal, outboard, space, experimental)
  tone ID                         show a tone + all its models (pick a model name/regex from here)
  build RECIPE.json [--out DIR] [--copy-to DIR] [--mono-only|--stereo-only]
  verify FILE.t3kpreset           parse a preset back and check every block resolves a model_url
  list [--dir DIR]                list presets in the preset folder (name + block count)
  install-templates               install bundled presets to preset folder

Auth:
  Official OAuth 2.0 PKCE flow (python t3k.py login) or direct API key / secret key:
  Set T3K_SECRET_KEY (or T3K_API_KEY) with a secret key (t3k_cs_...) or access token.
  Configure keys and OAuth at https://www.tone3000.com/settings
"""
import argparse, base64, hashlib, json, os, platform, re, secrets, struct, sys, time, uuid, webbrowser, zipfile
import xml.etree.ElementTree as ET
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
import urllib.request, urllib.error, urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler

API_BASE = "https://www.tone3000.com/api/v1"
OAUTH_AUTHORIZE_URL = f"{API_BASE}/oauth/authorize"
OAUTH_TOKEN_URL = f"{API_BASE}/oauth/token"
DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"

GEARS = ["amp", "amp-cab", "cab", "pedal", "outboard", "space", "experimental"]

# ----------------------------------------------------------------------------
# Auth & Token Management
# ----------------------------------------------------------------------------
def auth_file_path():
    custom = os.environ.get("T3K_AUTH_FILE")
    if custom:
        return custom
    return os.path.join(os.path.dirname(presets_dir()), "auth.json")

def load_stored_auth():
    path = auth_file_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def sync_plugin_auth(verbose=False):
    """
    Sync OAuth token and user profile to TONE3000 plugin's ui-preferences.settings.
    Ensures standalone app and DAW plugin open authenticated with native Bearer auth.
    """
    auth = load_stored_auth()
    token = auth.get("access_token")
    if not token:
        if verbose:
            print("No stored authentication found to sync to plugin.")
        return False

    if platform.system() == "Windows":
        prefs_file = os.path.expandvars(r"%APPDATA%\TONE3000\ui-preferences.settings")
    elif platform.system() == "Darwin":
        prefs_file = os.path.expanduser("~/Library/Application Support/TONE3000/ui-preferences.settings")
    else:
        prefs_file = os.path.expanduser("~/.config/TONE3000/ui-preferences.settings")

    os.makedirs(os.path.dirname(prefs_file), exist_ok=True)

    token_dict = {
        "access_token": token,
        "refresh_token": auth.get("refresh_token") or "",
        "expires_at": int(auth.get("expires_at", 0) * 1000) if auth.get("expires_at") else 0
    }
    user_dict = get_current_user(token)

    try:
        if os.path.exists(prefs_file):
            tree = ET.parse(prefs_file)
            root = tree.getroot()
        else:
            root = ET.Element("PROPERTIES")
            tree = ET.ElementTree(root)

        val_tokens = json.dumps(token_dict)
        existing_t = None
        for el in root.findall("VALUE"):
            if el.get("name") == "t3k_tokens":
                existing_t = el
                break

        if existing_t is not None:
            existing_t.set("val", val_tokens)
        else:
            elem = ET.SubElement(root, "VALUE")
            elem.set("name", "t3k_tokens")
            elem.set("val", val_tokens)

        if user_dict:
            val_user = json.dumps(user_dict)
            existing_u = None
            for el in root.findall("VALUE"):
                if el.get("name") == "t3k_cached_user":
                    existing_u = el
                    break
            if existing_u is not None:
                existing_u.set("val", val_user)
            else:
                elem = ET.SubElement(root, "VALUE")
                elem.set("name", "t3k_cached_user")
                elem.set("val", val_user)

        ET.indent(tree, space="  ")
        tree.write(prefs_file, encoding="utf-8", xml_declaration=True)
        if verbose:
            uname = f"@{user_dict.get('username')}" if user_dict else "authenticated session"
            print(f"Synced {uname} credentials to TONE3000 plugin ({prefs_file}).")
        return True
    except Exception as e:
        if verbose:
            print(f"Warning: could not sync auth to plugin preferences: {e}")
        return False

def save_stored_auth(auth_data):
    path = auth_file_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(auth_data, f, indent=2)
        sync_plugin_auth(verbose=False)
    except Exception as e:
        sys.stderr.write(f"Warning: could not save auth tokens to {path}: {e}\n")

def clear_stored_auth():
    path = auth_file_path()
    # Also clean up plugin ui-preferences if present
    if platform.system() == "Windows":
        prefs_file = os.path.expandvars(r"%APPDATA%\TONE3000\ui-preferences.settings")
    elif platform.system() == "Darwin":
        prefs_file = os.path.expanduser("~/Library/Application Support/TONE3000/ui-preferences.settings")
    else:
        prefs_file = os.path.expanduser("~/.config/TONE3000/ui-preferences.settings")
    if os.path.exists(prefs_file):
        try:
            tree = ET.parse(prefs_file)
            root = tree.getroot()
            modified = False
            for el in list(root.findall("VALUE")):
                if el.get("name") in ("t3k_tokens", "t3k_cached_user"):
                    root.remove(el)
                    modified = True
            if modified:
                ET.indent(tree, space="  ")
                tree.write(prefs_file, encoding="utf-8", xml_declaration=True)
        except Exception:
            pass

    if os.path.isfile(path):
        try:
            os.remove(path)
            return True
        except Exception:
            pass
    return False

def refresh_access_token(client_id, refresh_token):
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }).encode("utf-8")
    req = urllib.request.Request(
        OAUTH_TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            auth = load_stored_auth()
            auth["access_token"] = data["access_token"]
            if "refresh_token" in data:
                auth["refresh_token"] = data["refresh_token"]
            expires_in = data.get("expires_in", 3600)
            auth["expires_at"] = time.time() + expires_in
            save_stored_auth(auth)
            return data["access_token"]
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"Failed to refresh access token: {e.code} {e.read().decode('utf-8', errors='replace')}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"Failed to refresh access token: {e}\n")
        return None

def get_active_token():
    # 1. Environment variable override (direct Bearer token or secret key t3k_cs_...)
    for env_var in ("T3K_SECRET_KEY", "T3K_ACCESS_TOKEN", "T3K_API_KEY"):
        token = os.environ.get(env_var)
        if token and token.strip():
            return token.strip()

    # 2. Stored OAuth session or saved API key
    auth = load_stored_auth()
    access_token = auth.get("access_token")
    refresh_token = auth.get("refresh_token")
    client_id = auth.get("client_id")
    expires_at = auth.get("expires_at", float("inf"))

    if access_token:
        # Check if token needs proactive refresh (60s margin)
        if expires_at != float("inf") and time.time() > (expires_at - 60) and refresh_token and client_id:
            new_token = refresh_access_token(client_id, refresh_token)
            if new_token:
                return new_token
        return access_token

    return None

def generate_pkce():
    code_verifier = secrets.token_urlsafe(64)[:64]
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return code_verifier, code_challenge

class OAuthCallbackServer(HTTPServer):
    def __init__(self, server_address, RequestHandlerClass, target_state, target_path):
        super().__init__(server_address, RequestHandlerClass)
        self.target_state = target_state
        self.target_path = target_path
        self.auth_code = None
        self.auth_error = None
        self.timeout = 5.0

class OAuthCallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != self.server.target_path:
            self.send_response(404)
            self.end_headers()
            return

        qs = urllib.parse.parse_qs(parsed.query)
        state = qs.get("state", [None])[0]
        code = qs.get("code", [None])[0]
        error = qs.get("error", [None])[0]
        canceled = qs.get("canceled", [None])[0]

        if canceled == "true":
            self.server.auth_error = "Authorization was canceled by the user."
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body style='font-family:sans-serif;text-align:center;padding:40px;background:#111;color:#eee;'>"
                             b"<h2 style='color:#e53935;'>Authorization Canceled</h2><p>You can close this tab and return to your terminal.</p></body></html>")
            return

        if state != self.server.target_state:
            self.server.auth_error = "State mismatch (possible CSRF attack)."
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body style='font-family:sans-serif;text-align:center;padding:40px;background:#111;color:#eee;'>"
                             b"<h2 style='color:#e53935;'>Authentication Error</h2><p>State verification failed.</p></body></html>")
            return

        if error:
            self.server.auth_error = f"Authorization failed: {error}"
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<html><body style='font-family:sans-serif;text-align:center;padding:40px;background:#111;color:#eee;'>"
                             f"<h2 style='color:#e53935;'>Authentication Error</h2><p>{error}</p></body></html>".encode("utf-8"))
            return

        if code:
            self.server.auth_code = code
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body style='font-family:sans-serif;text-align:center;padding:40px;background:#111;color:#eee;'>"
                b"<h2 style='color:#4caf50;'>TONE3000 Authentication Successful</h2>"
                b"<p>You can close this tab and return to your terminal.</p>"
                b"</body></html>"
            )
        else:
            self.send_response(400)
            self.end_headers()

    def log_message(self, format, *args):
        # Silence access logs
        pass

def save_secret_key(key):
    key = key.strip()
    print("Verifying key with TONE3000 API...")
    user = get_current_user(key)
    if not user:
        sys.exit(
            "\nError: Could not authenticate with this Secret Key.\n"
            "Please ensure you copied the full key (starts with t3k_cs_) from https://www.tone3000.com/settings"
        )
    auth_data = {
        "access_token": key,
        "client_id": "direct_secret_key",
        "token_type": "bearer",
        "expires_at": float("inf"),
    }
    save_stored_auth(auth_data)
    uname = user.get("username")
    dname = user.get("display_name")
    print(f"\nSuccessfully authenticated as @{uname}" + (f" ({dname})" if dname else "") + "!")
    print(f"Credentials saved to: {auth_file_path()}")
    return True

def start_oauth_flow(client_id, redirect_uri=None, port=8080, no_browser=False):
    redirect_uri = redirect_uri or os.environ.get("T3K_REDIRECT_URI") or f"http://localhost:{port}/callback"
    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    listen_host = parsed_redirect.hostname or "127.0.0.1"
    listen_port = parsed_redirect.port or port
    target_path = parsed_redirect.path or "/callback"

    code_verifier, code_challenge = generate_pkce()
    state = secrets.token_urlsafe(32)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    authorize_url = f"{OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    auth_code = None
    if not no_browser:
        try:
            server = OAuthCallbackServer((listen_host, listen_port), OAuthCallbackHandler, state, target_path)
            print(f"\nOpening browser for TONE3000 OAuth authorization...")
            print(f"If the browser does not open automatically, visit:\n  {authorize_url}\n")
            webbrowser.open(authorize_url)

            print(f"Waiting for authorization callback on {redirect_uri} (timeout in 120s)...")
            start_time = time.time()
            while not server.auth_code and not server.auth_error:
                if time.time() - start_time > 120:
                    sys.exit("Login timed out waiting for browser callback. You can retry with --no-browser.")
                server.handle_request()

            if server.auth_error:
                sys.exit(f"Login failed: {server.auth_error}")
            auth_code = server.auth_code
        except OSError as e:
            print(f"Note: Could not bind local callback listener on {listen_host}:{listen_port} ({e}).")
            print("Falling back to manual code entry.\n")
            no_browser = True

    if no_browser or not auth_code:
        print(f"Visit this URL in your browser to authorize:\n  {authorize_url}\n")
        try:
            user_input = input("Enter the callback URL or authorization code: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return False

        if "code=" in user_input:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(user_input).query)
            auth_code = qs.get("code", [None])[0]
        else:
            auth_code = user_input

    if not auth_code:
        sys.exit("Error: No authorization code provided.")

    print("Exchanging authorization code for access tokens...")
    token_body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": auth_code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
    }).encode("utf-8")

    req = urllib.request.Request(
        OAUTH_TOKEN_URL,
        data=token_body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tokens = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        sys.exit(f"Token exchange failed (HTTP {e.code}):\n  {e.read().decode('utf-8', errors='replace')}")

    auth_data = {
        "client_id": client_id,
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token"),
        "expires_at": time.time() + tokens.get("expires_in", 3600),
        "token_type": tokens.get("token_type", "bearer"),
    }
    save_stored_auth(auth_data)
    print(f"Successfully logged in! Tokens saved to {auth_file_path()}")

    # Fetch and display current user
    user = get_current_user(auth_data["access_token"])
    if user:
        uname = user.get("username")
        dname = user.get("display_name")
        print(f"Authenticated as @{uname}" + (f" ({dname})" if dname else ""))
    return True

def login_flow(client_id=None, secret_key=None, redirect_uri=None, port=8080, no_browser=False):
    # Direct argument passed via --key
    if secret_key:
        return save_secret_key(secret_key)

    # Direct argument passed via --client-id
    if client_id:
        return start_oauth_flow(client_id, redirect_uri=redirect_uri, port=port, no_browser=no_browser)

    print("========================================")
    print("       TONE3000 Authentication          ")
    print("========================================")
    print("Keys can be generated at: https://www.tone3000.com/settings (under API Keys)\n")
    print("Select an option:")
    print("  [1] Secret Key (paste t3k_cs_... — fastest setup)")
    print("  [2] OAuth 2.0 PKCE (browser authorization with Publishable Key / client_id)")
    print("  [q] Quit\n")

    try:
        choice = input("Enter your choice [1/2]: ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        return False

    if choice in ("q", "quit", "exit"):
        print("Aborted.")
        return False

    if choice == "1":
        try:
            key = input("\nPaste your Secret Key (starts with t3k_cs_): ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return False
        if not key:
            sys.exit("Error: Secret Key cannot be empty.")
        return save_secret_key(key)

    elif choice == "2":
        try:
            cid = input("\nEnter your Publishable Key (client_id from settings): ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return False
        if not cid:
            sys.exit("Error: Publishable Key cannot be empty.")
        return start_oauth_flow(cid, redirect_uri=redirect_uri, port=port, no_browser=no_browser)

    else:
        # Check if user pasted a Secret Key directly into the choice prompt
        if choice.startswith("t3k_cs_"):
            return save_secret_key(choice)
        # Check if user pasted a long client_id directly into the choice prompt
        elif len(choice) > 10:
            return start_oauth_flow(choice, redirect_uri=redirect_uri, port=port, no_browser=no_browser)
        else:
            sys.exit(f"Invalid option '{choice}'. Please enter 1 or 2.")

# ----------------------------------------------------------------------------
# HTTP & API Client
# ----------------------------------------------------------------------------
def _req(url, query_params=None, body=None, token_override=None, retry_auth=True):
    token = token_override or get_active_token()
    if not token:
        sys.exit(
            "Authentication required.\n"
            "  Run `python scripts/t3k.py login` to authenticate with TONE3000,\n"
            "  or set T3K_SECRET_KEY / T3K_ACCESS_TOKEN with your key from https://www.tone3000.com/settings"
        )

    if query_params:
        filtered = {k: v for k, v in query_params.items() if v is not None}
        if filtered:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(filtered)}"

    hdr = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Tone3000-PresetBuilder/2.0",
    }
    data = None
    if body is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=hdr), timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace")[:400]
        # Auto refresh token on 401 if we have stored OAuth credentials
        if e.code == 401 and retry_auth and not token_override:
            stored = load_stored_auth()
            cid = stored.get("client_id")
            rt = stored.get("refresh_token")
            if cid and rt and cid != "direct_secret_key":
                new_token = refresh_access_token(cid, rt)
                if new_token:
                    return _req(url, query_params=None, body=body, token_override=new_token, retry_auth=False)

        if e.code in (401, 403):
            msg += (
                "\n  -> Authentication rejected. Your token may be expired or invalid.\n"
                "     Run `python scripts/t3k.py login` to re-authenticate, or verify your T3K_SECRET_KEY."
            )
        sys.exit(f"HTTP {e.code} for {url}\n  {msg}")

def api_get(path, params=None, token_override=None):
    url = f"{API_BASE}/{path.lstrip('/')}"
    return _req(url, query_params=params, token_override=token_override)

def get_current_user(token=None):
    try:
        return api_get("user", token_override=token)
    except Exception:
        return None

# ----------------------------------------------------------------------------
# User Preferences & Hierarchy Engine
# ----------------------------------------------------------------------------
PREF_TEMPLATES = {
    "default": {
        "name": "Rock & Studio Main",
        "hierarchy": {
            "brands": ["Marshall", "Mesa Boogie", "Fender", "Friedman", "Soldano", "Two-Rock"],
            "amps": ["JCM800 2203", "1959 Super Lead Plexi", "Mesa Dual Rectifier", "1965 Twin Reverb", "Soldano SLO-100"],
            "drives": ["Ibanez TS9 / TS808 Tube Screamer", "Klon Centaur", "Analogman King of Tone", "Marshall Bluesbreaker"],
            "cabs": ["4x12 Celestion Vintage 30", "4x12 Celestion Greenback", "2x12 Jensen C12N"],
            "reverbs": ["Plate", "Spring", "Room"],
            "artists": ["Slash", "David Gilmour", "Stevie Ray Vaughan", "Jerry Cantrell"],
        },
        "creators": {
            "preferred": [],
            "auto_boost_search": True,
            "last_synced": None,
        },
        "exclusions": {
            "brands": ["Bugera", "Line 6"],
            "gear_types": [],
        },
        "defaults": {
            "monitoring": "frfr",
            "voicing": "stereo",
            "dual_cab_mic_pairing": ["SM57", "MD421"],
        },
    },
    "modern-high-gain": {
        "name": "Modern High-Gain & Metal",
        "hierarchy": {
            "brands": ["Mesa Boogie", "Peavey", "EVH", "Diezel", "ENGL", "Bogner", "Soldano"],
            "amps": ["Peavey 5150 Block Letter", "Mesa Dual Rectifier Multi-Watt", "Diezel VH4", "ENGL Savage 120", "EVH 5150III"],
            "drives": ["Precision Drive", "Ibanez TS9 Tube Screamer", "Fortin 33", "Maxon OD808"],
            "cabs": ["Mesa Traditional 4x12 V30", "Bogner 4x12 V30 / T75", "Orange 4x12 V30"],
            "reverbs": ["Room", "Plate"],
            "artists": ["Mick Thomson", "Jim Root", "Adam Jones", "James Hetfield"],
        },
        "creators": {"preferred": [], "auto_boost_search": True, "last_synced": None},
        "exclusions": {"brands": [], "gear_types": []},
        "defaults": {"monitoring": "frfr", "voicing": "stereo", "dual_cab_mic_pairing": ["SM57", "MD421"]},
    },
    "vintage-blues": {
        "name": "Vintage Blues & Clean",
        "hierarchy": {
            "brands": ["Fender", "Two-Rock", "Vox", "Marshall", "Dumble"],
            "amps": ["1965 Twin Reverb", "1960 Tweed Deluxe 5E3", "Super Reverb", "Two-Rock Traditional Clean", "Vox AC30 Top Boost"],
            "drives": ["Analogman King of Tone", "Klon Centaur", "Ibanez TS808", "Marshall Bluesbreaker"],
            "cabs": ["2x12 Jensen C12N", "1x12 Celestion Alnico Blue", "4x10 Jensen P10R"],
            "reverbs": ["Spring", "Plate"],
            "artists": ["Stevie Ray Vaughan", "B.B. King", "John Mayer", "Larry Carlton"],
        },
        "creators": {"preferred": [], "auto_boost_search": True, "last_synced": None},
        "exclusions": {"brands": [], "gear_types": []},
        "defaults": {"monitoring": "frfr", "voicing": "stereo", "dual_cab_mic_pairing": ["SM57", "Royer R-121"]},
    },
    "british-crunch": {
        "name": "Classic British Crunch & 70s Rock",
        "hierarchy": {
            "brands": ["Marshall", "Vox", "Orange", "Hiwatt", "Park"],
            "amps": ["1959 Super Lead Plexi", "JCM800 2203", "Vox AC30", "Hiwatt DR103", "Orange OR120"],
            "drives": ["Dallas Rangemaster Treble Booster", "Boss SD-1 Super Overdrive", "Colorsound Overdriver", "ProCo Rat"],
            "cabs": ["Marshall 1960AX (Celestion Greenbacks)", "Hiwatt SE4122 (Fane)", "Vox 2x12 (Alnico Blue)"],
            "reverbs": ["Plate", "Room", "Spring"],
            "artists": ["Jimmy Page", "Ritchie Blackmore", "Pete Townshend", "Brian May", "Paul Kossoff"],
        },
        "creators": {"preferred": [], "auto_boost_search": True, "last_synced": None},
        "exclusions": {"brands": [], "gear_types": []},
        "defaults": {"monitoring": "frfr", "voicing": "stereo", "dual_cab_mic_pairing": ["SM57", "MD421"]},
    },
    "90s-grunge": {
        "name": "90s Grunge & Alternative",
        "hierarchy": {
            "brands": ["Mesa Boogie", "Fender", "Marshall", "Electro-Harmonix"],
            "amps": ["Mesa Dual Rectifier Rev F", "Fender Twin Reverb", "Marshall JCM800 2203", "Marshall JCM900"],
            "drives": ["Boss DS-1 Distortion", "Electro-Harmonix Big Muff Pi", "ProCo Rat", "Boss DS-2 Turbo Distortion"],
            "cabs": ["Mesa 4x12 (V30)", "Marshall 1960A (G12T-75)", "Fender 2x12"],
            "reverbs": ["Room", "Plate"],
            "artists": ["Kurt Cobain", "Jerry Cantrell", "Kim Thayil", "Billy Corgan", "Stone Gossard"],
        },
        "creators": {"preferred": [], "auto_boost_search": True, "last_synced": None},
        "exclusions": {"brands": [], "gear_types": []},
        "defaults": {"monitoring": "frfr", "voicing": "stereo", "dual_cab_mic_pairing": ["SM57", "MD421"]},
    },
    "di-reamp-studio": {
        "name": "DI Reamp into Physical Amps/Cabs",
        "hierarchy": {
            "brands": ["Marshall", "Mesa Boogie", "Peavey", "Fender", "Soldano"],
            "amps": ["Peavey 5150 (DI Preamp)", "Dual Rectifier (DI Preamp)", "JCM800 2203 (DI Preamp)"],
            "drives": ["Precision Drive", "Tube Screamer", "Klon Centaur"],
            "cabs": [],
            "reverbs": [],
            "artists": ["James Hetfield", "Adam Jones", "Mick Thomson"],
        },
        "creators": {"preferred": [], "auto_boost_search": True, "last_synced": None},
        "exclusions": {"brands": [], "gear_types": ["cab", "space"]},
        "defaults": {"monitoring": "di-reamp", "voicing": "mono", "dual_cab_mic_pairing": []},
    },
}

def preferences_file_path():
    custom = os.environ.get("T3K_PREFERENCES_FILE")
    if custom:
        return custom
    for local_name in [".t3kpreferences.json", "preferences.json"]:
        if os.path.isfile(local_name):
            return os.path.abspath(local_name)
    return os.path.join(os.path.dirname(presets_dir()), "preferences.json")

def default_preferences():
    return {
        "version": "1.0",
        "active_profile": "default",
        "profiles": json.loads(json.dumps(PREF_TEMPLATES)),
    }

def load_preferences():
    path = preferences_file_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "profiles" in data:
                    return data
        except Exception:
            pass
    return default_preferences()

def save_preferences(prefs):
    path = preferences_file_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
        return True
    except Exception as e:
        sys.stderr.write(f"Warning: could not save preferences to {path}: {e}\n")
        return False

def display_preferences(prefs=None, json_out=False):
    prefs = prefs or load_preferences()
    if json_out:
        print(json.dumps(prefs, indent=2))
        return
    active_name = prefs.get("active_profile", "default")
    profile = prefs.get("profiles", {}).get(active_name) or PREF_TEMPLATES.get("default")
    hierarchy = profile.get("hierarchy", {})
    creators = profile.get("creators", {})
    exclusions = profile.get("exclusions", {})
    defaults = profile.get("defaults", {})

    print("=" * 60)
    print(f"       TONE3000 PREFERENCES — Active Profile: [{active_name}]")
    if profile.get("name"):
        print(f"       {profile['name']}")
    print("=" * 60)
    print(f"Config File: {preferences_file_path()}\n")

    print("🎛️  MONITORING & VOICING DEFAULTS:")
    mon = str(defaults.get("monitoring", "frfr")).lower()
    mon_desc = "Cabs included (Studio Monitors / FRFR / Headphones)" if mon in ("frfr", "full") else "Preamp-Only (Real Power Amp & Cab / DI Reamp)"
    print(f"  • Monitoring:    {mon.upper()} — {mon_desc}")
    print(f"  • Voicing:       {str(defaults.get('voicing', 'stereo')).upper()}")
    if defaults.get("dual_cab_mic_pairing"):
        print(f"  • Dual-Mic Cabs: {' + '.join(defaults['dual_cab_mic_pairing'])}")

    print("\n🎸 GEAR HIERARCHY (in priority order):")
    if hierarchy.get("brands"):
        print(f"  • Preferred Brands:    {' > '.join(hierarchy['brands'])}")
    if hierarchy.get("amps"):
        print(f"  • Preferred Amps:      {' > '.join(hierarchy['amps'])}")
    if hierarchy.get("drives"):
        print(f"  • Preferred Drives:    {' > '.join(hierarchy['drives'])}")
    if hierarchy.get("cabs"):
        print(f"  • Preferred Cabs:      {' > '.join(hierarchy['cabs'])}")
    if hierarchy.get("reverbs"):
        print(f"  • Preferred Reverbs:   {' > '.join(hierarchy['reverbs'])}")
    if hierarchy.get("artists"):
        print(f"  • Reference Artists:   {', '.join(hierarchy['artists'])}")

    print("\n👤 CREATOR PREFERENCES:")
    pref_creators = creators.get("preferred", [])
    if pref_creators:
        print(f"  • Preferred Creators:  {', '.join('@' + c for c in pref_creators)}")
    else:
        print("  • Preferred Creators:  (none set — run `python scripts/t3k.py prefs sync` to auto-discover)")
    if creators.get("last_synced"):
        print(f"  • Last Synced:         {creators['last_synced']}")

    ex_brands = exclusions.get("brands", [])
    ex_gear = exclusions.get("gear_types", [])
    if ex_brands or ex_gear:
        print("\n🚫 EXCLUSIONS / BLACKLIST:")
        if ex_brands:
            print(f"  • Excluded Brands:     {', '.join(ex_brands)}")
        if ex_gear:
            print(f"  • Excluded Gear Types: {', '.join(ex_gear)}")
    print("=" * 60)

def set_preference_values(
    brands=None, amps=None, drives=None, cabs=None, reverbs=None, artists=None,
    creators=None, monitoring=None, voicing=None, exclude_brand=None, exclude_gear=None,
    profile_name=None
):
    prefs = load_preferences()
    active_name = profile_name or prefs.get("active_profile", "default")
    if active_name not in prefs.get("profiles", {}):
        prefs["profiles"][active_name] = json.loads(json.dumps(PREF_TEMPLATES.get("default", {})))

    prof = prefs["profiles"][active_name]
    h = prof.setdefault("hierarchy", {})
    d = prof.setdefault("defaults", {})
    c = prof.setdefault("creators", {})
    e = prof.setdefault("exclusions", {})

    def parse_list(val):
        if not val:
            return []
        return [x.strip() for x in str(val).split(",") if x.strip()]

    changes = []
    if brands is not None:
        h["brands"] = parse_list(brands)
        changes.append(f"Brands -> {' > '.join(h['brands'])}")
    if amps is not None:
        h["amps"] = parse_list(amps)
        changes.append(f"Amps -> {' > '.join(h['amps'])}")
    if drives is not None:
        h["drives"] = parse_list(drives)
        changes.append(f"Drives -> {' > '.join(h['drives'])}")
    if cabs is not None:
        h["cabs"] = parse_list(cabs)
        changes.append(f"Cabs -> {' > '.join(h['cabs'])}")
    if reverbs is not None:
        h["reverbs"] = parse_list(reverbs)
        changes.append(f"Reverbs -> {' > '.join(h['reverbs'])}")
    if artists is not None:
        h["artists"] = parse_list(artists)
        changes.append(f"Reference Artists -> {', '.join(h['artists'])}")
    if creators is not None:
        c["preferred"] = [x.lstrip("@") for x in parse_list(creators)]
        changes.append(f"Preferred Creators -> {', '.join('@' + x for x in c['preferred'])}")
    if monitoring is not None:
        m = "di-reamp" if monitoring.lower() in ("di", "di-reamp", "reamp") else "frfr"
        d["monitoring"] = m
        changes.append(f"Monitoring -> {m.upper()}")
    if voicing is not None:
        v = voicing.lower()
        if v not in ("stereo", "mono", "both"):
            v = "stereo"
        d["voicing"] = v
        changes.append(f"Voicing -> {v.upper()}")
    if exclude_brand is not None:
        cur = e.setdefault("brands", [])
        for b in parse_list(exclude_brand):
            if b not in cur:
                cur.append(b)
        changes.append(f"Excluded Brands -> {', '.join(cur)}")
    if exclude_gear is not None:
        cur = e.setdefault("gear_types", [])
        for g in parse_list(exclude_gear):
            if g not in cur:
                cur.append(g)
        changes.append(f"Excluded Gear Types -> {', '.join(cur)}")

    if changes:
        save_preferences(prefs)
        print(f"Updated preferences for profile [{active_name}]:")
        for ch in changes:
            print(f"  ✓ {ch}")
    else:
        print("No preference changes specified.")
    return True

def sync_preferences_from_tone3000(token=None):
    token = token or get_active_token()
    if not token:
        sys.exit(
            "Authentication required to sync creator preferences.\n"
            "  Run `python scripts/t3k.py login` first or provide a Secret Key."
        )
    user = get_current_user(token)
    uname = user.get("username") if user else "user"
    print(f"Syncing favorite and downloaded captures for @{uname} from tone3000.com...")

    counts = {}
    total_tones = 0

    # 1. Favorited tones (weight 2)
    try:
        favs = api_get("tones/favorited", {"page": 1, "page_size": 50}, token_override=token)
        fav_items = favs.get("data", []) if isinstance(favs, dict) else (favs if isinstance(favs, list) else [])
        for item in fav_items:
            u = item.get("user") or {}
            cname = u.get("username") if isinstance(u, dict) else None
            if cname and cname.lower() != uname.lower():
                counts[cname] = counts.get(cname, 0) + 2
                total_tones += 1
    except Exception as e:
        print(f"  (Note: could not retrieve favorited tones: {e})")

    # 2. Downloaded tones (weight 1)
    try:
        dls = api_get("tones/downloaded", {"page": 1, "page_size": 50}, token_override=token)
        dl_items = dls.get("data", []) if isinstance(dls, dict) else (dls if isinstance(dls, list) else [])
        for item in dl_items:
            u = item.get("user") or {}
            cname = u.get("username") if isinstance(u, dict) else None
            if cname and cname.lower() != uname.lower():
                counts[cname] = counts.get(cname, 0) + 1
                total_tones += 1
    except Exception as e:
        print(f"  (Note: could not retrieve downloaded tones: {e})")

    prefs = load_preferences()
    active_name = prefs.get("active_profile", "default")
    if active_name not in prefs.get("profiles", {}):
        prefs["profiles"][active_name] = json.loads(json.dumps(PREF_TEMPLATES.get("default", {})))

    prof = prefs["profiles"][active_name]
    if "creators" not in prof:
        prof["creators"] = {}

    if not counts:
        print(f"Found 0 favorited or downloaded captures on tone3000.com for @{uname}.")
        prof["creators"]["last_synced"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save_preferences(prefs)
        return False

    sorted_creators = [c for c, _ in sorted(counts.items(), key=lambda x: x[1], reverse=True)]
    print(f"Discovered {len(sorted_creators)} creator(s) across {total_tones} favorited/downloaded tone(s):")
    for idx, c in enumerate(sorted_creators[:8], 1):
        print(f"  [{idx}] @{c} ({counts[c]} engagement pts)")

    prof["creators"]["preferred"] = sorted_creators[:10]
    prof["creators"]["last_synced"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    save_preferences(prefs)
    print(f"\nSuccessfully updated preferred creators in profile [{active_name}] ({preferences_file_path()})!")
    return True

def load_template_profile(template_name, target_profile=None):
    if template_name not in PREF_TEMPLATES:
        sys.exit(f"Unknown template '{template_name}'. Available templates: {', '.join(PREF_TEMPLATES.keys())}")
    prefs = load_preferences()
    target = target_profile or template_name
    prefs.setdefault("profiles", {})[target] = json.loads(json.dumps(PREF_TEMPLATES[template_name]))
    prefs["active_profile"] = target
    save_preferences(prefs)
    print(f"Successfully loaded template '{template_name}' as profile [{target}] ({preferences_file_path()})!\n")
    display_preferences(prefs)

def interactive_prefs_wizard():
    print("=" * 60)
    print("       TONE3000 Tone Preference Setup Wizard")
    print("=" * 60)
    print("Configure your tone preferences in ~30 seconds.\n")

    # 1. Monitoring setup
    print("[1] Primary Monitoring Setup:")
    print("    (1) Studio Monitors / FRFR / Headphones (includes Cabs — recommended for most)")
    print("    (2) Real Power Amp & Cab (DI Preamp-Only / Reamp mode — NO cabs or reverbs)")
    try:
        m_choice = input("    Selection [1/2] (default: 1): ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        return
    monitoring = "di-reamp" if m_choice == "2" else "frfr"

    # 2. Voicing
    print("\n[2] Preset Voicing:")
    print("    (1) Stereo (complementary dual-blocks / wide stereo — recommended)")
    print("    (2) Mono (single chain)")
    print("    (3) Both (generate both mono and stereo variants)")
    try:
        v_choice = input("    Selection [1/2/3] (default: 1): ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        return
    voicing = "mono" if v_choice == "2" else ("both" if v_choice == "3" else "stereo")

    # 3. Preferred brands
    print("\n[3] Preferred Amp Brands (in priority order, comma-separated):")
    print("    Example: Marshall, Mesa Boogie, Fender, Friedman, Soldano")
    try:
        b_input = input("    Brands: ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        return

    # 4. Preferred drives
    print("\n[4] Preferred Boost / Drive Pedals (in priority order, comma-separated):")
    print("    Example: Tube Screamer, Klon Centaur, King of Tone")
    try:
        d_input = input("    Drives: ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        return

    # 5. Preferred cabs (if not di-reamp)
    c_input = ""
    if monitoring == "frfr":
        print("\n[5] Preferred Speaker / Cab Type:")
        print("    Example: 4x12 Celestion Vintage 30, 4x12 Greenback, 2x12 Jensen")
        try:
            c_input = input("    Cabs: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return

    prefs = load_preferences()
    active_name = prefs.get("active_profile", "default")
    set_preference_values(
        brands=b_input if b_input else None,
        drives=d_input if d_input else None,
        cabs=c_input if c_input else None,
        monitoring=monitoring,
        voicing=voicing,
        profile_name=active_name
    )
    print("\nSetup complete! You can view or edit your preferences anytime with `python scripts/t3k.py prefs`.")

def search(term, gear=None, n=10, sort="trending", architecture="2", creators=None, apply_prefs=True):
    all_results = []
    page = 1
    remaining = n

    prefs = load_preferences() if apply_prefs else None
    active = prefs.get("active_profile", "default") if prefs else "default"
    prof = prefs.get("profiles", {}).get(active, {}) if prefs else {}
    pref_creators = prof.get("creators", {}).get("preferred", []) if prof else []
    excluded_brands = [b.lower() for b in prof.get("exclusions", {}).get("brands", [])] if prof else []
    preferred_brands = [b.lower() for b in prof.get("hierarchy", {}).get("brands", [])] if prof else []

    while remaining > 0:
        page_size = min(remaining, 25)
        params = {
            "query": term or "",
            "page": page,
            "page_size": page_size,
            "sort": sort,
            "gears": gear if gear else None,
            "architecture": architecture,
        }
        if creators:
            params["creators"] = creators
        res = api_get("tones/search", params)
        batch = res.get("data", []) if isinstance(res, dict) else (res if isinstance(res, list) else [])
        if not batch:
            break
        all_results.extend(batch)
        remaining -= len(batch)
        if len(batch) < page_size:
            break
        page += 1

    if apply_prefs and all_results:
        filtered = []
        for r in all_results:
            u = r.get("user") or {}
            cname = (u.get("username") if isinstance(u, dict) else r.get("username") or "").lower()
            title = (r.get("title") or "").lower()
            makes = [m.get("name", "").lower() for m in r.get("makes") or [] if isinstance(m, dict)]

            # Check exclusions
            is_excluded = any(ex in title or any(ex in m for m in makes) for ex in excluded_brands)
            if is_excluded:
                continue

            # Calculate preference boost score
            score = 0
            if cname in [c.lower() for c in pref_creators]:
                rank_idx = [c.lower() for c in pref_creators].index(cname)
                score += max(10, 50 - rank_idx * 5)
            for b_idx, pb in enumerate(preferred_brands):
                if pb in title or any(pb in m for m in makes):
                    score += max(5, 30 - b_idx * 4)
                    break
            r["_pref_score"] = score
            filtered.append(r)

        filtered.sort(key=lambda x: x.get("_pref_score", 0), reverse=True)
        return filtered

    return all_results

_cache = {}
def tone_bundle(tone_id):
    """tone row, creator user info, models — everything a block needs."""
    if tone_id in _cache:
        return _cache[tone_id]

    t = api_get(f"tones/{tone_id}", {"architecture": "2"})
    if not t or not isinstance(t, dict):
        sys.exit(f"tone {tone_id} not found (private, deleted, or wrong id)")

    models_res = api_get("models", {"tone_id": tone_id, "page_size": 100, "architecture": "2"})
    ms = models_res.get("data", []) if isinstance(models_res, dict) else (models_res if isinstance(models_res, list) else [])
    if not ms:
        sys.exit(f"tone {tone_id} ('{t.get('title')}') has no downloadable models")

    _cache[tone_id] = (t, ms)
    return _cache[tone_id]

def pick_model(models, pattern):
    if pattern:
        for m in models:
            if re.search(pattern, m["name"], re.I):
                return m
        names = "\n    ".join(m["name"] for m in models)
        sys.exit(f"model pattern {pattern!r} matched nothing. Available:\n    {names}")
    return models[0]

def tone_json(t, ms):
    """The toneJson blob the plugin stores per block: Tone + models[] (with model_url)."""
    u = t.get("user") or {}
    platform_val = t.get("format") or t.get("platform") or "nam"
    return {
        "id": t["id"],
        "user_id": t.get("user_id") or u.get("id"),
        "title": t["title"],
        "description": t.get("description"),
        "created_at": t.get("created_at"),
        "updated_at": t.get("updated_at"),
        "published_at": t.get("published_at"),
        "gear": t.get("gear"),
        "format": platform_val,
        "images": t.get("images") or [],
        "is_public": t.get("is_public", True),
        "links": t.get("links") or [],
        "models_count": len(ms),
        "favorites_count": t.get("favorites_count", 0),
        "downloads_count": t.get("downloads_count", 0),
        "license": t.get("license"),
        "sizes": t.get("sizes"),
        "a1_models_count": t.get("a1_models_count", 0),
        "a2_models_count": t.get("a2_models_count", len(ms) if platform_val == "nam" else 0),
        "irs_count": len(ms) if platform_val == "ir" else 0,
        "custom_models_count": t.get("custom_models_count", 0),
        "is_favorite": t.get("is_favorite", False),
        "url": t.get("url") or f"https://www.tone3000.com/tones/{t['id']}",
        "user": {
            "id": u.get("id"),
            "username": u.get("username"),
            "display_name": u.get("display_name"),
            "is_verified": u.get("is_verified", False),
            "avatar_url": u.get("avatar_url"),
            "url": u.get("url") or f"https://www.tone3000.com/{u.get('username')}",
        },
        "makes": [{"id": x.get("id"), "name": x.get("name")} for x in t.get("makes") or [] if isinstance(x, dict)],
        "tags": [{"id": x.get("id"), "name": x.get("name")} for x in t.get("tags") or [] if isinstance(x, dict)],
        "models": ms,
    }

# ----------------------------------------------------------------------------
# JUCE ValueTree binary writer (juce_ValueTree.cpp / juce_Variant.cpp / OutputStream)
# ----------------------------------------------------------------------------
def cint(v):
    un, out = abs(v), bytearray()
    while un:
        out.append(un & 0xFF)
        un >>= 8
    return bytes([len(out) | (0x80 if v < 0 else 0)]) + bytes(out)

def jstr(s):
    return s.encode("utf-8") + b"\0"

def v_int(v):
    return cint(5) + b"\x01" + struct.pack("<i", v)

def v_dbl(v):
    return cint(9) + b"\x04" + struct.pack("<d", v)

def v_bool(v):
    return cint(1) + (b"\x02" if v else b"\x03")

def v_bin(data):
    """Serialize raw bytes as a JUCE binary var (varMarker_Binary = 8)."""
    return cint(len(data) + 1) + b"\x08" + bytes(data)

def v_str(s):
    u = s.encode("utf-8") + b"\0"
    return cint(len(u) + 1) + b"\x05" + u

def node(type_name, props, children):
    out = jstr(type_name) + cint(len(props))
    for name, val in (props.items() if isinstance(props, dict) else props):
        out += jstr(name)
        if isinstance(val, bool):
            out += v_bool(val)
        elif isinstance(val, int):
            out += v_int(val)
        elif isinstance(val, float):
            out += v_dbl(val)
        elif isinstance(val, (bytes, bytearray)):
            out += v_bin(val)
        else:
            out += v_str(str(val))
    out += cint(len(children))
    for c in children:
        out += c if isinstance(c, (bytes, bytearray)) else node(c["type"], c["props"], c["children"])
    return out

# ----------------------------------------------------------------------------
# Reader (for verify)
# ----------------------------------------------------------------------------
class Reader:
    def __init__(self, b):
        self.b, self.i = b, 0
    def byte(self):
        v = self.b[self.i]
        self.i += 1
        return v
    def cint(self):
        sb = self.byte()
        if sb == 0:
            return 0
        n = sb & 0x7F
        v = int.from_bytes(self.b[self.i:self.i+n], "little")
        self.i += n
        return -v if sb & 0x80 else v
    def jstr(self):
        j = self.b.index(b"\0", self.i)
        s = self.b[self.i:j].decode("utf-8")
        self.i = j + 1
        return s
    def var(self):
        n = self.cint()
        if n == 0:
            return None
        m = self.byte()
        payload = self.b[self.i:self.i+n-1]
        self.i += n - 1
        if m == 1:
            return struct.unpack("<i", payload)[0]
        if m == 2:
            return True
        if m == 3:
            return False
        if m == 4:
            return struct.unpack("<d", payload)[0]
        if m == 5:
            return payload.rstrip(b"\0").decode("utf-8")
        if m == 6:
            return struct.unpack("<q", payload)[0]
        if m == 8:
            return payload  # Raw binary bytes (e.g. CachedModel data)
        return payload
    def node(self):
        t = self.jstr()
        props = {}
        for _ in range(self.cint()):
            k = self.jstr()
            props[k] = self.var()
        kids = [self.node() for _ in range(self.cint())]
        return {"type": t, "props": props, "children": kids}

# ----------------------------------------------------------------------------
# Preset assembly
# ----------------------------------------------------------------------------
LEVEL = {  # outputGain normalized: 0.5 = 0 dB, each 0.1 = 4.8 dB. Cab IRs get +7.7 dB to offset the plugin's -18 dB short-IR pad.
    "cab": 0.66,
}
DEFAULT_MIX = {"space": 0.3}
DEFAULT_PARAMS = {  # denormalized units, same as the plugin's own Params block
    "outputLevel": 0.5, "inputLevel": 0.5, "toneBass": 5.0, "toneMid": 5.0, "toneTreble": 5.5, "toneEqEnabled": 1.0,
    "gateThreshold": -80.0, "gateEnabled": 1.0, "chainPanLeft": 0.0, "chainPanRight": 1.0, "chainPanLinked": 1.0,
    "outputBalance": 0.5, "spreadEnabled": 0.0, "alignEnabled": 0.0,
}

def get_local_models_dir():
    if platform.system() == "Windows":
        base = os.path.expandvars(r"%APPDATA%\TONE3000\LocalModels")
    elif platform.system() == "Darwin":
        base = os.path.expanduser("~/Library/Application Support/TONE3000/LocalModels")
    else:
        base = os.path.expanduser("~/.config/TONE3000/LocalModels")
    os.makedirs(base, exist_ok=True)
    return base

_model_cache = {}

def get_model_bytes(model_url, model_id=None, name=None):
    if not model_url:
        return None
    
    if model_id and model_id in _model_cache:
        return _model_cache[model_id]

    disk_dir = get_local_models_dir()
    url_fn = model_url.rstrip("/").split("/")[-1]
    safe_fn = f"m_{model_id}_{url_fn}" if model_id else url_fn
    disk_path = os.path.join(disk_dir, safe_fn)

    if os.path.isfile(disk_path) and os.path.getsize(disk_path) > 100:
        try:
            with open(disk_path, "rb") as f:
                data = f.read()
                if model_id:
                    _model_cache[model_id] = data
                return data
        except Exception:
            pass

    token = get_active_token()
    hdr = {
        "User-Agent": "Tone3000-PresetBuilder/2.0",
        "Accept": "*/*",
    }
    if token:
        hdr["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(model_url, headers=hdr)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                if len(data) > 100:
                    try:
                        with open(disk_path, "wb") as f:
                            f.write(data)
                    except Exception:
                        pass
                    if model_id:
                        _model_cache[model_id] = data
                    return data
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception:
            break
    return None

def resolve_block(spec, embed_model=True):
    t, ms = tone_bundle(int(spec["tone"]))
    m = pick_model(ms, spec.get("model"))
    gear = t.get("gear")
    fmt = t.get("format") or t.get("platform") or "nam"
    mix = float(spec.get("mix", DEFAULT_MIX.get(gear, 1.0)))
    out = float(spec.get("outGain", LEVEL.get(gear, 0.5)))
    inp = float(spec.get("inGain", 0.5))

    model_data = None
    if embed_model and m and m.get("model_url"):
        model_data = get_model_bytes(m["model_url"], m.get("id"), m.get("name"))

    return {
        "id": uuid.uuid4().hex,
        "type": "ir" if fmt == "ir" else "nam",
        "gear": gear,
        "toneId": t["id"],
        "title": t["title"],
        "modelId": m["id"],
        "modelName": m["name"],
        "modelData": model_data,
        "json": json.dumps(tone_json(t, ms), separators=(",", ":"), ensure_ascii=False),
        "mix": mix,
        "out": out,
        "in": inp,
        "enabled": bool(spec.get("enabled", True)),
        "slim": float(spec.get("slimSize", 0.5)),
    }

def block_node(b):
    children = []
    if b.get("modelData"):
        cached_model = node("CachedModel", [("modelId", b["modelId"]), ("data", b["modelData"])], [])
        children.append(node("ModelCache", [], [cached_model]))
    return node(
        "ChainBlock",
        [
            ("id", b["id"]), ("type", b["type"]), ("enabled", b["enabled"]), ("normalize", True),
            ("slimSize", b["slim"]), ("inputGain", b["in"]), ("outputGain", b["out"]), ("mix", b["mix"]),
            ("toneId", b["toneId"]), ("toneJson", b["json"]), ("activeModelId", b["modelId"]),
        ],
        children,
    )

def preset_bytes(name, left, right, stereo, branch_after_id, params):
    snap = node(
        "ChainSnapshot",
        [("stereoEnabled", stereo), ("branchSide", "left"), ("branchAfterBlockId", branch_after_id or "")],
        [node("ChainBlocks", [], [block_node(b) for b in left]),
         node("RightChainBlocks", [], [block_node(b) for b in right])],
    )
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})
    par = node("Params", [], [node("Param", [("id", k), ("value", float(v))], []) for k, v in p.items()])
    return b"T3KB" + node("T3KPreset", [("schemaVersion", 1), ("name", name)], [snap, par])

def build_recipe(r, out_dir, copy_to=None, mono=True, stereo=True, named=False):
    written = []
    left = [resolve_block(s) for s in r["chain"]]
    variants = []
    st = r.get("stereo")
    if mono or not st:
        variants.append((r["name"], left, [], False, None))
    if stereo and st:
        left2 = [resolve_block(s) for s in r["chain"]]
        right = [resolve_block(s) for s in st.get("right", [])]
        bi = st.get("branchAfter")
        bid = left2[int(bi)]["id"] if bi is not None else None
        variants.append((r["name"] + " [Stereo]", left2, right, True, bid))
    for name, L, R, is_st, bid in variants:
        data = preset_bytes(name, L, R, is_st, bid, r.get("params"))
        safe = re.sub(r"[^\w\- \[\]]+", "", name).strip()
        fname = (safe + ".t3kpreset") if named else (uuid.uuid4().hex + ".t3kpreset")
        path = os.path.join(out_dir, fname)
        with open(path, "wb") as f:
            f.write(data)
        written.append(path)
        if copy_to:
            os.makedirs(copy_to, exist_ok=True)
            with open(os.path.join(copy_to, safe + ".t3kpreset"), "wb") as f:
                f.write(data)
        print(f"== {name}  ->  {path}")
        for b in L:
            print(f"     L [{b['type']}/{b['gear']}] {b['title']} :: {b['modelName']}  (out {b['out']}, mix {b['mix']})")
        for b in R:
            print(f"     R [{b['type']}/{b['gear']}] {b['title']} :: {b['modelName']}  (out {b['out']}, mix {b['mix']})")
    return written

# ----------------------------------------------------------------------------
# Preset folder detection (mirrors PresetManager.cpp: userApplicationDataDirectory/TONE3000/Presets)
# ----------------------------------------------------------------------------
def presets_dir():
    s = platform.system()
    if s == "Windows":
        base = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
    elif s == "Darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "TONE3000", "Presets")

def hydrate_preset(path, verbose=False):
    """
    Ensure a .t3kpreset embeds ModelCache for all active models.
    Returns (success, message_or_size).
    """
    try:
        with open(path, "rb") as f:
            b = f.read()
    except Exception as e:
        return False, f"Could not read file: {e}"

    if b[:4] != b"T3KB":
        return False, "Not a .t3kpreset (bad magic)"

    r = Reader(b[4:])
    tree = r.node()

    modified = False

    def process_node(nd):
        nonlocal modified
        t = nd["type"]
        props = nd["props"]
        kids = nd["children"]

        if t == "ChainBlock" and props.get("type") != "insert":
            has_cache = any(k["type"] == "ModelCache" for k in kids)
            if not has_cache:
                active_id = props.get("activeModelId")
                tj_str = props.get("toneJson")
                if active_id and tj_str:
                    try:
                        tj = json.loads(tj_str) if isinstance(tj_str, str) else tj_str
                        model_obj = next((m for m in tj.get("models", []) if m.get("id") == active_id), None)
                        if model_obj and model_obj.get("model_url"):
                            data = get_model_bytes(model_obj["model_url"], active_id, model_obj.get("name"))
                            if data:
                                cm = node("CachedModel", [("modelId", active_id), ("data", data)], [])
                                mc = node("ModelCache", [], [cm])
                                new_kids = [mc] + [k for k in kids if k["type"] != "ModelCache"]
                                modified = True
                                return node(t, props, [process_node(k) if isinstance(k, dict) else k for k in new_kids])
                    except Exception as e:
                        if verbose:
                            print(f"Hydration warning for block {props.get('id')}: {e}")
        return node(t, props, [process_node(k) if isinstance(k, dict) else k for k in kids])

    hydrated_bytes = b"T3KB" + process_node(tree)
    if modified:
        with open(path, "wb") as f:
            f.write(hydrated_bytes)
        return True, len(hydrated_bytes)
    return False, "Already self-contained"

def hydrate_command(target="all", custom_dir=None):
    sync_plugin_auth(verbose=True)
    target_dir = custom_dir or presets_dir()
    files = []

    if os.path.isfile(target):
        files = [os.path.abspath(target)]
    elif os.path.isdir(target):
        files = [os.path.join(os.path.abspath(target), f) for f in sorted(os.listdir(target)) if f.endswith(".t3kpreset")]
    elif target == "templates":
        skill_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "presets"))
        for root, _, fns in os.walk(skill_dir):
            for fn in sorted(fns):
                if fn.endswith(".t3kpreset"):
                    files.append(os.path.join(root, fn))
    else:  # "all" or "presets"
        if os.path.isdir(target_dir):
            files = [os.path.join(target_dir, f) for f in sorted(os.listdir(target_dir)) if f.endswith(".t3kpreset")]

    if not files:
        print(f"No .t3kpreset files found for target '{target}'.")
        return

    print(f"Hydrating {len(files)} preset(s) with ModelCache for 100% offline playback...")
    hydrated_cnt, cached_cnt, notice_cnt = 0, 0, 0
    for idx, fpath in enumerate(files):
        fname = os.path.basename(fpath)
        ok, res = hydrate_preset(fpath)
        if ok:
            hydrated_cnt += 1
            print(f"  [{idx+1}/{len(files)}] Hydrated {fname} ({res // 1024} KB)")
        elif res == "Already self-contained":
            cached_cnt += 1
        else:
            notice_cnt += 1
            print(f"  [{idx+1}/{len(files)}] Notice {fname}: {res}")
    print(f"DONE — {hydrated_cnt} newly hydrated, {cached_cnt} already self-contained, {notice_cnt} notices.")

def install_templates(category, out_dir, source_dir=None):
    src_root = source_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "presets")
    src_root = os.path.abspath(src_root)
    cats = ["standard", "di-reamp", "artists"] if category == "all" else [category]
    out_dir = out_dir or presets_dir()
    os.makedirs(out_dir, exist_ok=True)
    installed = []
    for cat in cats:
        cat_dir = os.path.join(src_root, cat)
        files_to_install = []
        if os.path.isdir(cat_dir):
            for fn in sorted(os.listdir(cat_dir)):
                if fn.endswith(".t3kpreset"):
                    files_to_install.append((fn, os.path.join(cat_dir, fn), None))

        # Fallback: if presets are not stored locally (e.g. lightweight Claude skill package), download directly from GitHub
        if not files_to_install:
            print(f"Local '{cat}' folder not found. Downloading presets from GitHub repository...")
            try:
                api_url = f"https://api.github.com/repos/tlennon-ie/Tone3000-PresetBuilder/contents/skill/tone3000-preset-builder/presets/{cat}"
                req = urllib.request.Request(api_url, headers={"User-Agent": "Tone3000-PresetBuilder"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    items = json.loads(resp.read().decode("utf-8"))
                    for it in items:
                        if it["name"].endswith(".t3kpreset") and it.get("download_url"):
                            files_to_install.append((it["name"], None, it["download_url"]))
            except Exception as e:
                print(f"(could not fetch '{cat}' presets from GitHub: {e})")

        for fn, local_src, download_url in files_to_install:
            dst = os.path.join(out_dir, fn)
            if local_src:
                with open(local_src, "rb") as fsrc, open(dst, "wb") as fdst:
                    fdst.write(fsrc.read())
            elif download_url:
                try:
                    req = urllib.request.Request(download_url, headers={"User-Agent": "Tone3000-PresetBuilder"})
                    with urllib.request.urlopen(req, timeout=15) as fsrc, open(dst, "wb") as fdst:
                        fdst.write(fsrc.read())
                except Exception as e:
                    print(f"Failed to download {fn}: {e}")
                    continue
            if dst.endswith(".t3kpreset"):
                hydrate_preset(dst)
            installed.append(dst)
            print(f"installed [{cat}]  {fn}")
    sync_plugin_auth(verbose=True)
    print(f"DONE — {len(installed)} template preset(s) installed to {out_dir}")
    return installed

def package_skill(output_zip=None):
    """Package the skill directory into a lightweight, Claude-compliant zip archive."""
    skill_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    out_path = output_zip or os.path.abspath(os.path.join(skill_dir, "..", "..", "tone3000-preset-builder.zip"))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    skill_md = os.path.join(skill_dir, "SKILL.md")
    if os.path.isfile(skill_md):
        with open(skill_md, "r", encoding="utf-8") as f:
            content = f.read()
            match = re.search(r"^description:\s*(.*)$", content, re.MULTILINE)
            if match and ("<" in match.group(1) or ">" in match.group(1)):
                sys.exit("Error: SKILL.md description contains '<' or '>'. Please remove XML tags before packaging.")

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for root, _, files in os.walk(skill_dir):
            if "presets" in root or "__pycache__" in root or ".git" in root:
                continue
            for f in files:
                if f.endswith((".zip", ".pyc")) or f.startswith(".") or f == "artist-rig-library.md":
                    continue
                abs_p = os.path.join(root, f)
                rel_p = os.path.relpath(abs_p, skill_dir).replace("\\", "/")
                z.write(abs_p, rel_p)
    print(f"Packaged Claude-compliant skill: {out_path} ({os.path.getsize(out_path)} bytes)")
    return out_path

def verify(path, quiet=False):
    with open(path, "rb") as f:
        b = f.read()
    if b[:4] != b"T3KB":
        raise ValueError("bad magic (not a .t3kpreset)")
    root = Reader(b[4:]).node()
    if root["type"] != "T3KPreset":
        raise ValueError("root is not T3KPreset")
    snap = next(c for c in root["children"] if c["type"] == "ChainSnapshot")
    problems, blocks = [], []
    for lane in snap["children"]:
        for blk in lane["children"]:
            if blk["type"] != "ChainBlock":
                continue
            p = blk["props"]
            try:
                tj = json.loads(p["toneJson"])
                models = tj.get("models") or []
                m = next((x for x in models if x["id"] == p["activeModelId"]), None)
                if not m or not m.get("model_url"):
                    problems.append(f"{tj.get('title')}: activeModelId not in models[]")
                cached_model = next((c for c in blk.get("children", []) if c["type"] == "ModelCache"), None)
                cache_status = ""
                if cached_model and cached_model.get("children"):
                    cm = cached_model["children"][0]
                    d = cm["props"].get("data")
                    sz = len(d) // 1024 if isinstance(d, (bytes, bytearray)) else 0
                    cache_status = f" [cached {sz} KB]"
                else:
                    cache_status = " [network only]"
                blocks.append((lane["type"], tj.get("title"), m["name"] if m else "?", (m["model_url"] if m else "?") + cache_status))
            except Exception as e:
                problems.append(f"block {p.get('id')}: {e}")
    if not quiet:
        print(f"{root['props'].get('name')}  stereo={snap['props'].get('stereoEnabled')}  branch={snap['props'].get('branchAfterBlockId') or '-'}")
        for lane, title, mname, url in blocks:
            print(f"  {'L' if lane=='ChainBlocks' else 'R'} {title} :: {mname}\n      {url}")
        for pr in problems:
            print("  PROBLEM:", pr)
    return root["props"].get("name"), len(blocks), problems

# ----------------------------------------------------------------------------
# Artist Rig Memory Database (Equipboard & Rig Rundown Reference)
# ----------------------------------------------------------------------------
def rig_memory_paths():
    cand = [
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "references", "artist-rig-memory.json")),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "skill", "tone3000-preset-builder", "references", "artist-rig-memory.json")),
        os.path.abspath("skill/tone3000-preset-builder/references/artist-rig-memory.json"),
        os.path.abspath("references/artist-rig-memory.json"),
    ]
    for p in cand:
        if os.path.isfile(p):
            return p
    return cand[0]

def load_rig_memory():
    p = rig_memory_paths()
    if not os.path.isfile(p):
        return [], p
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f), p

def save_rig_memory(rigs, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rigs, f, indent=2, ensure_ascii=False)

def rig_command(query, add_path, json_mode):
    rigs, mem_path = load_rig_memory()

    if add_path:
        if not os.path.isfile(add_path):
            sys.exit(f"File not found: {add_path}")
        with open(add_path, "r", encoding="utf-8") as f:
            new_data = json.load(f)
        if isinstance(new_data, dict):
            new_data = [new_data]
        existing_ids = {r["id"] for r in rigs}
        for item in new_data:
            if not item.get("id"):
                item["id"] = re.sub(r"[^\w\-]+", "-", f"{item.get('artist', 'artist')}-{item.get('song', 'tone')}").lower()
            if item["id"] in existing_ids:
                rigs = [item if r["id"] == item["id"] else r for r in rigs]
                print(f"Updated rig profile: {item['id']}")
            else:
                rigs.append(item)
                existing_ids.add(item["id"])
                print(f"Added new rig profile: {item['id']}")
        save_rig_memory(rigs, mem_path)
        print(f"Successfully saved {len(rigs)} profiles to {mem_path}")
        return

    q = (query or "").strip().lower()

    if not q or q == "list":
        if json_mode:
            print(json.dumps([{"id": r["id"], "artist": r["artist"], "song": r["song"], "genres": r.get("genres", [])} for r in rigs], indent=2))
            return
        print(f"\nTONE3000 Artist Rig Memory ({len(rigs)} profiles in {os.path.basename(mem_path)}):\n")
        print(f"{'ID':<34} {'Artist':<24} {'Song / Era':<24}")
        print("-" * 84)
        for r in rigs:
            print(f"{r['id']:<34} {r.get('artist', ''):<24} {r.get('song', ''):<24}")
        print("\nUse `python scripts/t3k.py rig <term>` to view full hardware specs & TONE3000 mappings.")
        return

    matches = []
    for r in rigs:
        blob = " ".join([
            r.get("id", ""),
            r.get("artist", ""),
            r.get("song", ""),
            " ".join(r.get("genres", [])),
            " ".join(r.get("guitars", [])),
            " ".join(r.get("pedals", [])),
            r.get("amp", ""),
            r.get("cab", ""),
            r.get("outboard", ""),
            r.get("notes", ""),
        ]).lower()
        if q in blob:
            matches.append(r)

    if not matches:
        print(f"No artist rig profiles found matching '{query}'. Run `python scripts/t3k.py rig list` to see all.")
        return

    if json_mode:
        print(json.dumps(matches, indent=2))
        return

    print(f"\nFound {len(matches)} matching artist rig profile(s):\n")
    for r in matches:
        print("=" * 75)
        print(f"{r.get('artist', 'Artist')} — {r.get('song', 'Song')} ({r.get('year', '')})")
        print("=" * 75)
        if r.get("genres"):
            print(f"  Genres:       {', '.join(r['genres'])}")
        if r.get("equipboard_url"):
            print(f"  Equipboard:   {r['equipboard_url']}")
        if r.get("guitars"):
            print(f"  Guitars:      {', '.join(r['guitars'])}")
        if r.get("pedals"):
            print(f"  Pedals:       {', '.join(r['pedals'])}")
        if r.get("amp"):
            print(f"  Amplifier:    {r['amp']}")
        if r.get("cab"):
            print(f"  Cabinet/Spk:  {r['cab']}")
        if r.get("outboard"):
            print(f"  Outboard:     {r['outboard']}")
        if r.get("reverb"):
            print(f"  Reverb/Space: {r['reverb']}")
        if r.get("notes"):
            print(f"  Notes:        {r['notes']}")
        if r.get("stereo_strategy"):
            print(f"  Stereo:       {r['stereo_strategy']}")
        if r.get("t3k_chain"):
            print("  TONE3000 Chain Mapping:")
            for b in r["t3k_chain"]:
                mix_s = f", mix={b['mix']}" if "mix" in b else ""
                print(f"    [{b.get('gear', 'gear')}] Tone {b.get('tone')}: {b.get('name', '')} (model: {b.get('model', '')}{mix_s})")
        print()

# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    # Rig memory command
    rg = sub.add_parser("rig", help="query or update offline artist rig memory database")
    rg.add_argument("query", nargs="?", default="", help="artist, song, or gear search term (or 'list')")
    rg.add_argument("--add", help="path to new rig JSON profile to add to memory")
    rg.add_argument("--json", action="store_true", help="output matching rigs as JSON")

    # Auth commands
    lg = sub.add_parser("login", help="authenticate with TONE3000 via OAuth 2.0 PKCE or Secret Key")
    lg.add_argument("--client-id", help="TONE3000 Publishable Key (client_id)")
    lg.add_argument("--key", "--secret-key", dest="secret_key", help="direct Secret Key (t3k_cs_...) to save")
    lg.add_argument("--port", type=int, default=8080, help="local callback port (default: 8080)")
    lg.add_argument("--redirect-uri", help="override redirect URI (default: http://localhost:8080/callback)")
    lg.add_argument("--no-browser", action="store_true", help="manual code entry for headless/terminal environments")

    sub.add_parser("logout", help="clear locally stored authentication tokens")
    sub.add_parser("whoami", help="show authenticated user information")
    sub.add_parser("sync-auth", help="sync OAuth credentials to TONE3000 plugin ui-preferences")

    # Preferences command
    pr = sub.add_parser("prefs", help="view, configure, or sync user tone & gear preferences")
    pr.add_argument("action", nargs="?", default="show", choices=["show", "init", "set", "sync", "template", "profile"], help="prefs action: show (default), init, set, sync, template, profile")
    pr.add_argument("target", nargs="?", help="template name or profile name")
    pr.add_argument("--interactive", action="store_true", help="run guided questionnaire for prefs init")
    pr.add_argument("--template", choices=list(PREF_TEMPLATES.keys()), help="template name to seed or load")
    pr.add_argument("--brands", help="comma-separated preferred brands in priority order")
    pr.add_argument("--amps", help="comma-separated preferred amp models")
    pr.add_argument("--drives", help="comma-separated preferred drive/boost pedals")
    pr.add_argument("--cabs", help="comma-separated preferred cabinet/speaker types")
    pr.add_argument("--reverbs", help="comma-separated preferred reverb types")
    pr.add_argument("--artists", help="comma-separated fallback reference artists")
    pr.add_argument("--creators", help="comma-separated preferred TONE3000 creators")
    pr.add_argument("--monitoring", choices=["frfr", "full", "di-reamp", "di"], help="monitoring setup: frfr/full (includes cabs) or di-reamp/di (preamp-only)")
    pr.add_argument("--voicing", choices=["stereo", "mono", "both"], help="default voicing: stereo, mono, or both")
    pr.add_argument("--exclude-brand", help="add brand to exclusion blacklist")
    pr.add_argument("--exclude-gear", help="add gear type to exclusion blacklist")
    pr.add_argument("--profile", help="specify or switch active profile")
    pr.add_argument("--json", action="store_true", help="output preferences as raw JSON")

    # Preset / Search commands
    sub.add_parser("presets-dir", help="print the user preset folder for this OS")
    s = sub.add_parser("search", help="search TONE3000 catalog")
    s.add_argument("term")
    s.add_argument("--gear", choices=GEARS, help="filter by gear type")
    s.add_argument("--n", type=int, default=10, help="number of results")
    s.add_argument("--sort", default="trending", choices=["trending", "best-match", "newest", "oldest", "downloads-all-time"])
    s.add_argument("--creators", help="filter by creator username")
    s.add_argument("--no-prefs", action="store_true", help="disable preference ranking/boosting")
    s.add_argument("--json", action="store_true", help="output raw JSON")

    t = sub.add_parser("tone", help="show tone details and model variants")
    t.add_argument("id", type=int)

    b = sub.add_parser("build", help="build preset files from recipe JSON")
    b.add_argument("recipe")
    b.add_argument("--out", help="destination folder (default: TONE3000 presets folder)")
    b.add_argument("--copy-to", help="optional secondary folder to copy named presets to")
    b.add_argument("--mono-only", action="store_true")
    b.add_argument("--stereo-only", action="store_true")
    b.add_argument("--named", action="store_true", help="use human-readable preset names as filenames instead of UUIDs")

    v = sub.add_parser("verify", help="verify a .t3kpreset file")
    v.add_argument("file")

    l = sub.add_parser("list", help="list presets in preset folder")
    l.add_argument("--dir", help="directory to list (default: TONE3000 presets folder)")

    it = sub.add_parser("install-templates", help="install bundled presets")
    it.add_argument("--category", choices=["standard", "di-reamp", "artists", "all"], default="all")
    it.add_argument("--out")
    it.add_argument("--source", help="folder containing standard/ and di-reamp/ subfolders")

    hd = sub.add_parser("hydrate", help="embed ModelCache into existing .t3kpreset files for offline playback")
    hd.add_argument("target", nargs="?", default="all", help="target: 'all', 'presets', 'templates', or path to file/folder")
    hd.add_argument("--dir", help="custom folder of presets to hydrate")

    ps = sub.add_parser("package-skill", help="package the skill into a Claude-compliant zip archive")
    ps.add_argument("--out", help="destination zip path (default: tone3000-preset-builder.zip at project root)")

    a = ap.parse_args()

    if a.cmd == "rig":
        rig_command(a.query, a.add, a.json)
    elif a.cmd == "login":
        login_flow(client_id=a.client_id, secret_key=a.secret_key, redirect_uri=a.redirect_uri, port=a.port, no_browser=a.no_browser)
    elif a.cmd == "logout":
        if clear_stored_auth():
            print("Successfully logged out. Stored tokens cleared.")
        else:
            print("No stored tokens found.")
    elif a.cmd == "sync-auth":
        sync_plugin_auth(verbose=True)
    elif a.cmd == "whoami":
        token = get_active_token()
        if not token:
            print("Not logged in. Run `python scripts/t3k.py login` or set T3K_SECRET_KEY.")
            return
        user = get_current_user(token)
        if user:
            print(f"Username:     @{user.get('username')}")
            if user.get("display_name"):
                print(f"Display Name: {user.get('display_name')}")
            print(f"ID:           {user.get('id')}")
            if user.get("url"):
                print(f"Profile:      {user.get('url')}")
            print(f"Verified:     {user.get('is_verified', False)}")
        else:
            print("Could not retrieve user info (token may be invalid or expired).")
    elif a.cmd == "prefs":
        setter_flags_present = any([
            a.brands, a.amps, a.drives, a.cabs, a.reverbs, a.artists,
            a.creators, a.monitoring, a.voicing, a.exclude_brand, a.exclude_gear
        ])
        action = "set" if setter_flags_present and a.action == "show" else a.action

        if action == "show":
            display_preferences(json_out=a.json)
        elif action == "init":
            if a.interactive:
                interactive_prefs_wizard()
            else:
                tmpl = a.template or a.target or "default"
                load_template_profile(tmpl, target_profile="default")
        elif action == "set":
            set_preference_values(
                brands=a.brands,
                amps=a.amps,
                drives=a.drives,
                cabs=a.cabs,
                reverbs=a.reverbs,
                artists=a.artists,
                creators=a.creators,
                monitoring=a.monitoring,
                voicing=a.voicing,
                exclude_brand=a.exclude_brand,
                exclude_gear=a.exclude_gear,
                profile_name=a.profile or a.target,
            )
        elif action == "sync":
            sync_preferences_from_tone3000()
        elif action == "template":
            tmpl = a.target or a.template
            if not tmpl:
                print(f"Please specify a template name: {', '.join(PREF_TEMPLATES.keys())}")
                return
            load_template_profile(tmpl)
        elif action == "profile":
            prof_name = a.target or a.profile
            prefs = load_preferences()
            if not prof_name:
                print(f"Active Profile: [{prefs.get('active_profile', 'default')}]")
                print(f"Available Profiles: {', '.join(prefs.get('profiles', {}).keys())}")
                return
            if prof_name in prefs.get("profiles", {}):
                prefs["active_profile"] = prof_name
                save_preferences(prefs)
                print(f"Switched active profile to [{prof_name}].")
            else:
                tmpl = a.template or "default"
                load_template_profile(tmpl, target_profile=prof_name)
    elif a.cmd == "presets-dir":
        d = presets_dir()
        print(d)
        print("exists" if os.path.isdir(d) else "NOT FOUND — is the TONE3000 plugin/app installed and run once?")
    elif a.cmd == "search":
        res = search(a.term, a.gear, a.n, a.sort, creators=a.creators, apply_prefs=not a.no_prefs)
        if a.json:
            print(json.dumps(res, indent=2))
            return
        if not res:
            print(f"No tones found matching '{a.term}'.")
            return
        for r in res:
            u = r.get("user") or {}
            uname = u.get("username") if isinstance(u, dict) else r.get("username")
            fmt = r.get("format") or r.get("platform") or "nam"
            pref_marker = " ★" if r.get("_pref_score", 0) > 0 else ""
            print(f"{r['id']:>6}  {r['title']}{pref_marker}  [{r.get('gear')}/{fmt}]  dl={r.get('downloads_count', 0)} fav={r.get('favorites_count', 0)} by {uname}")
            if r.get("makes"):
                make_names = [m.get("name") if isinstance(m, dict) else str(m) for m in r["makes"]]
                print(f"        makes: {', '.join(make_names)}")
            if r.get("tags"):
                tag_names = [tg.get("name") if isinstance(tg, dict) else str(tg) for tg in r["tags"]]
                print(f"        tags:  {', '.join(tag_names[:10])}")
    elif a.cmd == "tone":
        t, ms = tone_bundle(a.id)
        u = t.get("user") or {}
        uname = u.get("username") if isinstance(u, dict) else t.get("username")
        fmt = t.get("format") or t.get("platform") or "nam"
        print(f"{t['id']}  {t['title']}  [{t.get('gear')}/{fmt}]  by {uname}")
        if t.get("makes"):
            make_names = [m.get("name") if isinstance(m, dict) else str(m) for m in t["makes"]]
            print(f"  makes: {', '.join(make_names)}")
        if t.get("tags"):
            tag_names = [tg.get("name") if isinstance(tg, dict) else str(tg) for tg in t["tags"]]
            print(f"  tags:  {', '.join(tag_names)}")
        if t.get("description"):
            desc = t["description"].replace("\r\n", " ").replace("\n", " ")[:400]
            print(f"  desc:  {desc}")
        print(f"  models ({len(ms)}):")
        for m in ms:
            arch = f" (A{m.get('architecture_version')})" if m.get("architecture_version") else ""
            print(f"    {m['id']}  {m['name']}{arch}")
    elif a.cmd == "build":
        with open(a.recipe, encoding="utf-8-sig") as f:
            recipes = json.load(f)
        if isinstance(recipes, dict):
            recipes = [recipes]
        out = a.out or presets_dir()
        os.makedirs(out, exist_ok=True)

        prefs = load_preferences()
        active = prefs.get("active_profile", "default")
        prof_defaults = prefs.get("profiles", {}).get(active, {}).get("defaults", {})
        pref_voicing = str(prof_defaults.get("voicing", "both")).lower()

        gen_mono = not a.stereo_only
        gen_stereo = not a.mono_only
        if not a.stereo_only and not a.mono_only:
            if pref_voicing == "mono":
                gen_stereo = False
            elif pref_voicing == "stereo":
                gen_mono = False

        pref_monitoring = str(prof_defaults.get("monitoring", "frfr")).lower()
        if pref_monitoring in ("di-reamp", "di"):
            for r in recipes:
                has_cab_or_space = any(b.get("gear") in ("cab", "space") for b in r.get("chain", []))
                if has_cab_or_space:
                    print(f"Notice: Active profile monitoring is set to '{pref_monitoring.upper()}' (preamp-only), but preset '{r.get('name')}' includes cab/reverb blocks.")

        allw = []
        for r in recipes:
            allw += build_recipe(r, out, a.copy_to, mono=gen_mono, stereo=gen_stereo, named=a.named)
        bad = 0
        for w in allw:
            _, n, probs = verify(w, quiet=True)
            if probs or n == 0:
                bad += 1
                print("VERIFY FAILED:", w, probs)
        print(f"DONE — {len(allw)} preset file(s) written to {out}, {bad} failed verification")
    elif a.cmd == "verify":
        _, n, probs = verify(a.file)
        print("OK" if n and not probs else "FAILED")
    elif a.cmd == "install-templates":
        install_templates(a.category, a.out, a.source)
    elif a.cmd == "hydrate":
        hydrate_command(target=a.target, custom_dir=a.dir)
    elif a.cmd == "package-skill":
        package_skill(a.out)
    elif a.cmd == "list":
        d = a.dir or presets_dir()
        if not os.path.isdir(d):
            print(f"Presets directory not found: {d}")
            return
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".t3kpreset"):
                try:
                    name, n, probs = verify(os.path.join(d, fn), quiet=True)
                    print(f"{fn}  {name}  ({n} blocks{', PROBLEMS' if probs else ''})")
                except Exception as e:
                    print(f"{fn}  <unreadable: {e}>")

if __name__ == "__main__":
    main()

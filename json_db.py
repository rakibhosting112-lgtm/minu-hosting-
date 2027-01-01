import os
import json
import base64
import hashlib
import hmac
import datetime
import uuid
import secrets
import threading
from typing import Dict, List, Optional

DEFAULT_PACKAGES = [
    {
        "id": "starter",
        "name": "Starter",
        "price": 99,
        "duration_days": 7,
        "bot_limit": 1,
        "cpu_cores": 0.5,
        "ram_mb": 256,
        "disk_mb": 512,
        "features": ["1 bot workspace", "256 MB RAM", "512 MB disk", "7 days validity", "Community support"],
        "active": True,
    },
    {
        "id": "pro",
        "name": "Pro",
        "price": 299,
        "duration_days": 30,
        "bot_limit": 3,
        "cpu_cores": 1,
        "ram_mb": 1024,
        "disk_mb": 2048,
        "features": ["3 bot workspaces", "1 GB RAM", "2 GB disk", "30 days validity", "Priority support"],
        "active": True,
    },
    {
        "id": "business",
        "name": "Business",
        "price": 799,
        "duration_days": 30,
        "bot_limit": 10,
        "cpu_cores": 2,
        "ram_mb": 2048,
        "disk_mb": 5120,
        "features": ["10 bot workspaces", "2 GB RAM", "5 GB disk", "30 days validity", "Dedicated support"],
        "active": True,
    },
]

DEFAULT_SETTINGS = {
    "auto_approve": False,
    "auto_approve_payments": False,
    "currency": "BDT",
    "ram_display_multiplier": 2,
}


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    db_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100000)
    return f"{salt.hex()}:{db_hash.hex()}"

# --- Recoverable password vault ---
# Operators want to read a stored password instead of resetting it every time.
# A hash cannot be read back, so a second, encrypted copy is kept beside it.
# The key lives outside the database file (env var or data/.vault_key) so a
# leaked database.json alone does not expose any password.

VAULT_KEY_FILE = "data/.vault_key"
_VAULT_KEY: Optional[bytes] = None
_VAULT_LOCK = threading.Lock()


def _vault_key() -> bytes:
    global _VAULT_KEY
    if _VAULT_KEY is not None:
        return _VAULT_KEY

    with _VAULT_LOCK:
        if _VAULT_KEY is not None:
            return _VAULT_KEY

        env_key = os.environ.get("PASSWORD_VAULT_KEY")
        if env_key:
            _VAULT_KEY = hashlib.sha256(env_key.encode("utf-8")).digest()
            return _VAULT_KEY

        try:
            with open(VAULT_KEY_FILE, "rb") as fh:
                stored = fh.read().strip()
            if stored:
                _VAULT_KEY = bytes.fromhex(stored.decode())
                return _VAULT_KEY
        except (OSError, ValueError):
            pass

        key = os.urandom(32)
        os.makedirs(os.path.dirname(VAULT_KEY_FILE), exist_ok=True)
        fd = os.open(VAULT_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key.hex().encode())
        _VAULT_KEY = key
        return _VAULT_KEY


def _subkey(label: bytes) -> bytes:
    return hmac.new(_vault_key(), label, hashlib.sha256).digest()


def _keystream(nonce: bytes, length: int) -> bytes:
    key = _subkey(b"enc")
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _is_past(iso_timestamp: Optional[str]) -> bool:
    if not iso_timestamp:
        return False
    try:
        return datetime.datetime.fromisoformat(iso_timestamp) <= datetime.datetime.now()
    except ValueError:
        return False


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    data = plain.encode("utf-8")
    nonce = os.urandom(16)
    body = bytes(a ^ b for a, b in zip(data, _keystream(nonce, len(data))))
    tag = hmac.new(_subkey(b"mac"), nonce + body, hashlib.sha256).digest()[:16]
    return "v1:" + base64.b64encode(nonce + tag + body).decode("ascii")


def decrypt_secret(token: Optional[str]) -> Optional[str]:
    if not token or not token.startswith("v1:"):
        return None
    try:
        raw = base64.b64decode(token[3:])
        nonce, tag, body = raw[:16], raw[16:32], raw[32:]
        expected = hmac.new(_subkey(b"mac"), nonce + body, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return None
        return bytes(a ^ b for a, b in zip(body, _keystream(nonce, len(body)))).decode("utf-8")
    except Exception:
        return None


def verify_password(plain: str, hashed: str) -> bool:
    try:
        salt_hex, hash_hex = hashed.split(":")
        salt = bytes.fromhex(salt_hex)
        expected_hash = bytes.fromhex(hash_hex)
        db_hash = hashlib.pbkdf2_hmac('sha256', plain.encode('utf-8'), salt, 100000)
        return db_hash == expected_hash
    except Exception:
        return False

class JSONDatabase:
    def __init__(self, filepath: str = "data/database.json"):
        self.filepath = filepath
        self.lock = threading.Lock()
        self._ensure_db_exists()

    def _ensure_db_exists(self):
        directory = os.path.dirname(self.filepath)
        if directory and not os.path.exists(directory):
            os.makedirs(directory, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(directory, 0o711)
                except Exception:
                    pass
            
        with self.lock:
            # If DB doesn't exist, create it with default schema
            if not os.path.exists(self.filepath):
                default_data = {
                    "settings": {
                        "auto_approve": False
                    },
                    "users": {},
                    "bots": {}
                }
                default_password = os.environ.get("ADMIN_PASSWORD", "admin123")
                hashed = hash_password(default_password)
                default_data["users"]["admin"] = {
                    "username": "admin",
                    "password_hash": hashed,
                    "role": "admin",
                    "status": "approved",
                    "ip_address": "127.0.0.1",
                    "device_name": "Local Server",
                    "registered_at": datetime.datetime.now().isoformat(),
                    "bot_limit": 999
                }
                with open(self.filepath, "w") as f:
                    json.dump(default_data, f, indent=4)
            else:
                # If DB exists, make sure 'settings' key exists (for backward compatibility)
                try:
                    with open(self.filepath, "r") as f:
                        data = json.load(f)
                    changed = False
                    if "settings" not in data:
                        data["settings"] = {"auto_approve": False}
                        changed = True
                    # Check that default admin exists
                    if "admin" not in data["users"]:
                        default_password = os.environ.get("ADMIN_PASSWORD", "admin123")
                        data["users"]["admin"] = {
                            "username": "admin",
                            "password_hash": hash_password(default_password),
                            "role": "admin",
                            "status": "approved",
                            "ip_address": "127.0.0.1",
                            "device_name": "Local Server",
                            "registered_at": datetime.datetime.now().isoformat(),
                            "bot_limit": 999
                        }
                        changed = True
                    # Check roles and statuses in existing users
                    for username, user in data["users"].items():
                        if "role" not in user:
                            user["role"] = "admin" if username == "admin" else "user"
                            changed = True
                        if "status" not in user:
                            user["status"] = "approved"
                            changed = True
                        if "ip_address" not in user:
                            user["ip_address"] = "127.0.0.1" if username == "admin" else "unknown"
                            changed = True
                        if "device_name" not in user:
                            user["device_name"] = "Local Server" if username == "admin" else "unknown"
                            changed = True
                        if "registered_at" not in user:
                            # set back to some default time
                            user["registered_at"] = datetime.datetime.now().isoformat()
                            changed = True
                        if "bot_limit" not in user:
                            user["bot_limit"] = 999 if user.get("role") == "admin" else 3
                            changed = True
                    if changed:
                        with open(self.filepath, "w") as f:
                            json.dump(data, f, indent=4)
                except Exception as e:
                    print("Error updating database schema on boot:", e)
        self._ensure_schema()

                    
        # Ensure database file permissions are private (0o600) on Linux
        if os.name != "nt" and os.path.exists(self.filepath):
            try:
                os.chmod(self.filepath, 0o600)
            except Exception:
                pass

    def _ensure_schema(self):
        """Adds newer schema sections (packages, transactions, backups, plan fields)."""
        with self.lock:
            data = self._read()
            changed = False

            settings = data.setdefault("settings", {})
            for key, value in DEFAULT_SETTINGS.items():
                if key not in settings:
                    settings[key] = value
                    changed = True

            for section in ("packages", "transactions", "backups"):
                if section not in data:
                    data[section] = {}
                    changed = True

            for package in DEFAULT_PACKAGES:
                if package["id"] not in data["packages"]:
                    data["packages"][package["id"]] = dict(package)
                    changed = True

            for package in data["packages"].values():
                if "cpu_cores" not in package:
                    # Older records predate the CPU allowance; derive a sane default.
                    ram = package.get("ram_mb") or 512
                    package["cpu_cores"] = 0.5 if ram <= 512 else (1 if ram <= 1024 else 2)
                    changed = True

            for user in data.get("users", {}).values():
                for field in ("plan_id", "plan_name", "plan_started_at", "plan_expires_at"):
                    if field not in user:
                        user[field] = None
                        changed = True

            if changed:
                self._write(data)

    def _read(self) -> dict:
        with open(self.filepath, "r") as f:
            return json.load(f)

    def _write(self, data: dict):
        with open(self.filepath, "w") as f:
            json.dump(data, f, indent=4)
        if os.name != "nt":
            try:
                os.chmod(self.filepath, 0o600)
            except Exception:
                pass

    # --- Settings ---
    def get_setting(self, key: str, default=None):
        with self.lock:
            data = self._read()
            return data.get("settings", {}).get(key, default)

    def set_setting(self, key: str, value):
        with self.lock:
            data = self._read()
            if "settings" not in data:
                data["settings"] = {}
            data["settings"][key] = value
            self._write(data)

    # --- Sessions ("remember me") ---
    def create_session(self, token: str, username: str, days: int = 30) -> dict:
        with self.lock:
            data = self._read()
            sessions = data.setdefault("sessions", {})
            expires = (datetime.datetime.now() + datetime.timedelta(days=days)).isoformat()
            sessions[token] = {"username": username, "expires_at": expires}
            self._write(data)
            return sessions[token]

    def get_session(self, token: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            session = data.get("sessions", {}).get(token)
            if not session:
                return None
            try:
                expired = datetime.datetime.fromisoformat(session["expires_at"]) < datetime.datetime.now()
            except (KeyError, ValueError):
                expired = True
            if expired:
                del data["sessions"][token]
                self._write(data)
                return None
            return session

    def delete_session(self, token: str):
        with self.lock:
            data = self._read()
            if data.get("sessions", {}).pop(token, None) is not None:
                self._write(data)

    def delete_user_sessions(self, username: str):
        with self.lock:
            data = self._read()
            sessions = data.get("sessions", {})
            stale = [t for t, s in sessions.items() if s.get("username") == username]
            for token in stale:
                del sessions[token]
            if stale:
                self._write(data)

    def purge_expired_sessions(self):
        with self.lock:
            data = self._read()
            sessions = data.get("sessions", {})
            now = datetime.datetime.now()
            stale = []
            for token, session in sessions.items():
                try:
                    if datetime.datetime.fromisoformat(session["expires_at"]) < now:
                        stale.append(token)
                except (KeyError, ValueError):
                    stale.append(token)
            for token in stale:
                del sessions[token]
            if stale:
                self._write(data)

    # --- Activity log (audit trail) ---
    def add_activity(self, username: str, action: str, detail: str = "", ip: str = ""):
        with self.lock:
            data = self._read()
            entries = data.setdefault("activity", [])
            entries.insert(0, {
                "id": uuid.uuid4().hex[:12],
                "username": username or "-",
                "action": action,
                "detail": detail,
                "ip": ip,
                "at": datetime.datetime.now().isoformat(timespec="seconds"),
            })
            del entries[2000:]
            self._write(data)

    def get_activity(self, username: Optional[str] = None, limit: int = 100) -> List[dict]:
        with self.lock:
            entries = self._read().get("activity", [])
            if username:
                entries = [e for e in entries if e.get("username") == username]
            return entries[:limit]

    def get_user_sessions(self, username: str) -> List[dict]:
        with self.lock:
            sessions = self._read().get("sessions", {})
            return [
                {"token": token, **session}
                for token, session in sessions.items()
                if session.get("username") == username
            ]

    # --- User Operations ---
    def get_user(self, username: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            return data["users"].get(username)

    def get_all_users(self) -> List[dict]:
        with self.lock:
            data = self._read()
            return list(data["users"].values())

    def create_user(self, username: str, password_plain: str, role: str = "user", 
                    status: str = "pending", ip_address: str = "unknown", 
                    device_name: str = "unknown", bot_limit: int = 3) -> Optional[dict]:
        with self.lock:
            data = self._read()
            if username in data["users"]:
                return None # User already exists
            
            user_data = {
                "username": username,
                "password_hash": hash_password(password_plain),
                "password_enc": encrypt_secret(password_plain),
                "role": role,
                "status": status,
                "ip_address": ip_address,
                "device_name": device_name,
                "registered_at": datetime.datetime.now().isoformat(),
                "bot_limit": 999 if role == "admin" else bot_limit,
                "subscriptions": []
            }
            data["users"][username] = user_data
            self._write(data)
            return user_data

    def update_user_status(self, username: str, status: str) -> bool:
        with self.lock:
            data = self._read()
            if username in data["users"] and username != "admin": # Admin status cannot be changed
                data["users"][username]["status"] = status
                self._write(data)
                return True
            return False

    def update_user_bot_limit(self, username: str, limit: int) -> bool:
        with self.lock:
            data = self._read()
            if username in data["users"]:
                data["users"][username]["bot_limit"] = limit
                self._write(data)
                return True
            return False

    def update_admin_password(self, username: str, new_password: str) -> bool:
        with self.lock:
            data = self._read()
            if username in data["users"]:
                data["users"][username]["password_hash"] = hash_password(new_password)
                data["users"][username]["password_enc"] = encrypt_secret(new_password)
                self._write(data)
                return True
            return False

    def remember_password(self, username: str, plain: str) -> None:
        """Captures the plaintext of an account created before the vault existed."""
        with self.lock:
            data = self._read()
            user = data["users"].get(username)
            if not user or not plain:
                return
            if decrypt_secret(user.get("password_enc")) == plain:
                return
            user["password_enc"] = encrypt_secret(plain)
            self._write(data)

    # --- Self-service password reset requests ---
    def create_password_reset(self, username: str, ip_address: str = "", hours: int = 24) -> dict:
        with self.lock:
            data = self._read()
            resets = data.setdefault("password_resets", {})
            now = datetime.datetime.now()

            # A user only ever has one live request; asking again replaces it.
            for code in [c for c, r in resets.items()
                         if r.get("username") == username and r.get("status") == "pending"]:
                resets.pop(code, None)

            code = "RST-" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
            resets[code] = {
                "code": code,
                "username": username,
                "status": "pending",
                "requested_at": now.isoformat(),
                "expires_at": (now + datetime.timedelta(hours=hours)).isoformat(),
                "ip_address": ip_address,
                "temp_password_enc": "",
                "resolved_at": None,
            }
            self._write(data)
            return dict(resets[code])

    def get_password_reset(self, code: str) -> Optional[dict]:
        with self.lock:
            record = self._read().get("password_resets", {}).get((code or "").upper())
            if not record:
                return None
            if _is_past(record.get("expires_at")) and record.get("status") == "pending":
                record = dict(record, status="expired")
            return dict(record)

    def list_password_resets(self, status: Optional[str] = None) -> List[dict]:
        with self.lock:
            resets = self._read().get("password_resets", {})
            rows = []
            for record in resets.values():
                row = dict(record)
                if _is_past(row.get("expires_at")) and row.get("status") == "pending":
                    row["status"] = "expired"
                if status and row.get("status") != status:
                    continue
                rows.append(row)
            rows.sort(key=lambda r: r.get("requested_at") or "", reverse=True)
            return rows

    def approve_password_reset(self, code: str, new_password: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            resets = data.setdefault("password_resets", {})
            record = resets.get((code or "").upper())
            if not record or record.get("status") != "pending":
                return None
            record["status"] = "approved"
            record["temp_password_enc"] = encrypt_secret(new_password)
            record["resolved_at"] = datetime.datetime.now().isoformat()
            self._write(data)
            return dict(record)

    def reject_password_reset(self, code: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            resets = data.setdefault("password_resets", {})
            record = resets.get((code or "").upper())
            if not record or record.get("status") != "pending":
                return None
            record["status"] = "rejected"
            record["resolved_at"] = datetime.datetime.now().isoformat()
            self._write(data)
            return dict(record)

    def get_stored_password(self, username: str) -> Optional[str]:
        with self.lock:
            user = self._read()["users"].get(username)
            return decrypt_secret(user.get("password_enc")) if user else None

    def delete_user(self, username: str) -> bool:
        with self.lock:
            data = self._read()
            if username in data["users"] and username != "admin": # Admin cannot be deleted
                del data["users"][username]
                # Optional: Delete all bots belonging to this user
                bots_to_delete = [bid for bid, bot in data["bots"].items() if bot.get("owner") == username]
                for bid in bots_to_delete:
                    del data["bots"][bid]
                self._write(data)
                return True
            return False

    def verify_password(self, plain: str, hashed: str) -> bool:
        return verify_password(plain, hashed)

    # --- Bot CRUD ---
    def create_bot(self, bot_id: str, name: str, source_type: str, 
                   owner: str,
                   entrypoint: str = "bot.py", 
                   git_url: Optional[str] = None, 
                   git_branch: Optional[str] = "main",
                   env_vars: Optional[Dict[str, str]] = None,
                   auto_restart: bool = True) -> dict:
        with self.lock:
            data = self._read()
            
            bot_data = {
                "id": bot_id,
                "name": name,
                "owner": owner,
                "source_type": source_type, # 'zip', 'git', 'paste'
                "git_url": git_url,
                "git_branch": git_branch or "main",
                "entrypoint": entrypoint,
                "env_vars": env_vars or {},
                "auto_restart": auto_restart,
                "status": "stopped", # stopped, running, error, installing
                "created_at": datetime.datetime.now().isoformat(),
                "bot_username": None,
                "bot_telegram_name": None
            }
            data["bots"][bot_id] = bot_data
            self._write(data)
            return bot_data

    def get_bot(self, bot_id: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            return data["bots"].get(bot_id)

    def get_all_bots(self) -> List[dict]:
        with self.lock:
            data = self._read()
            return list(data["bots"].values())

    def get_user_bots(self, username: str) -> List[dict]:
        with self.lock:
            data = self._read()
            return [bot for bot in data["bots"].values() if bot.get("owner") == username]

    def update_bot(self, bot_id: str, updates: dict) -> Optional[dict]:
        with self.lock:
            data = self._read()
            if bot_id in data["bots"]:
                for key, val in updates.items():
                    if key in ["name", "entrypoint", "env_vars", "auto_restart", "status", "git_url", "git_branch", "owner", "bot_username", "bot_telegram_name", "requirements_hash"]:
                        data["bots"][bot_id][key] = val
                self._write(data)
                return data["bots"][bot_id]
            return None

    def delete_bot(self, bot_id: str) -> bool:
        with self.lock:
            data = self._read()
            if bot_id in data["bots"]:
                del data["bots"][bot_id]
                self._write(data)
                return True
            return False


    # --- Hosting Packages ---
    def get_packages(self) -> List[dict]:
        with self.lock:
            data = self._read()
            return list(data.get("packages", {}).values())

    def get_package(self, package_id: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            return data.get("packages", {}).get(package_id)

    def save_package(self, package: dict) -> dict:
        with self.lock:
            data = self._read()
            packages = data.setdefault("packages", {})
            record = dict(packages.get(package["id"], {}))
            record.update(package)
            record.setdefault("created_at", datetime.datetime.now().isoformat())
            record["updated_at"] = datetime.datetime.now().isoformat()
            packages[package["id"]] = record
            self._write(data)
            return record

    def delete_package(self, package_id: str) -> bool:
        with self.lock:
            data = self._read()
            if package_id in data.get("packages", {}):
                del data["packages"][package_id]
                self._write(data)
                return True
            return False

    # --- User Plans ---
    def get_user_subscriptions(self, username: str) -> List[dict]:
        with self.lock:
            data = self._read()
            user = data.get("users", {}).get(username) or {}
            return [dict(sub) for sub in user.get("subscriptions") or []]

    def set_user_subscriptions(self, username: str, subscriptions: List[dict]) -> bool:
        with self.lock:
            data = self._read()
            user = data.get("users", {}).get(username)
            if not user:
                return False
            user["subscriptions"] = [dict(sub) for sub in subscriptions]
            self._write(data)
            return True

    # --- Payment Transactions ---
    def create_transaction(self, transaction: dict) -> dict:
        with self.lock:
            data = self._read()
            data.setdefault("transactions", {})[transaction["id"]] = transaction
            self._write(data)
            return transaction

    def get_transaction(self, transaction_id: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            return data.get("transactions", {}).get(transaction_id)

    def get_user_transactions(self, username: str) -> List[dict]:
        with self.lock:
            data = self._read()
            items = [t for t in data.get("transactions", {}).values() if t.get("username") == username]
        return sorted(items, key=lambda t: t.get("created_at", ""), reverse=True)

    def delete_transaction(self, transaction_id: str) -> bool:
        with self.lock:
            data = self._read()
            if data.get("transactions", {}).pop(transaction_id, None) is None:
                return False
            self._write(data)
            return True

    def clear_transactions(self, statuses: List[str], before: Optional[str] = None) -> int:
        with self.lock:
            data = self._read()
            transactions = data.get("transactions", {})
            doomed = [
                key for key, txn in transactions.items()
                if txn.get("status") in statuses
                and (before is None or txn.get("created_at", "") < before)
            ]
            for key in doomed:
                transactions.pop(key, None)
            if doomed:
                self._write(data)
            return len(doomed)

    def get_all_transactions(self) -> List[dict]:
        with self.lock:
            data = self._read()
            items = list(data.get("transactions", {}).values())
        return sorted(items, key=lambda t: t.get("created_at", ""), reverse=True)

    def update_transaction(self, transaction_id: str, updates: dict) -> Optional[dict]:
        allowed = {"status", "processed_at", "starts_at", "expires_at", "note", "txid", "paid_at",
                   "manual_review", "requested_at"}
        with self.lock:
            data = self._read()
            transaction = data.get("transactions", {}).get(transaction_id)
            if not transaction:
                return None
            for key, value in updates.items():
                if key in allowed:
                    transaction[key] = value
            self._write(data)
            return transaction

    # --- Deposit claims (one on-chain transfer can only ever be credited once) ---
    def claim_txid(self, txid: str, order_id: str, username: str) -> bool:
        """Atomically reserves a transaction id. Returns False when it is already used."""
        key = txid.lower()
        with self.lock:
            data = self._read()
            claims = data.setdefault("deposit_claims", {})
            if key in claims:
                return False
            claims[key] = {
                "order_id": order_id,
                "username": username,
                "claimed_at": datetime.datetime.now().isoformat(),
            }
            self._write(data)
            return True

    def release_txid(self, txid: str) -> None:
        key = txid.lower()
        with self.lock:
            data = self._read()
            claims = data.get("deposit_claims", {})
            if claims.pop(key, None) is not None:
                self._write(data)

    def get_txid_claim(self, txid: str) -> Optional[dict]:
        return self._read().get("deposit_claims", {}).get(txid.lower())

    # --- Backups ---
    def create_backup_record(self, backup: dict) -> dict:
        with self.lock:
            data = self._read()
            data.setdefault("backups", {})[backup["id"]] = backup
            self._write(data)
            return backup

    def get_backup(self, backup_id: str) -> Optional[dict]:
        with self.lock:
            data = self._read()
            return data.get("backups", {}).get(backup_id)

    def get_user_backups(self, username: str) -> List[dict]:
        with self.lock:
            data = self._read()
            items = [b for b in data.get("backups", {}).values() if b.get("username") == username]
        return sorted(items, key=lambda b: b.get("created_at", ""), reverse=True)

    def delete_backup(self, backup_id: str) -> bool:
        with self.lock:
            data = self._read()
            if backup_id in data.get("backups", {}):
                del data["backups"][backup_id]
                self._write(data)
                return True
            return False

# Global instance
db = JSONDatabase()

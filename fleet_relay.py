"""
PC Remote Sentinel — Fleet Relay Engine
Cross-network communication bridge using MQTT over TLS with AES-256-GCM encryption.
Enables full remote management of multiple PCs whether on Local Wi-Fi, Ethernet, Mobile Hotspot, 4G/5G, or CGNAT.
"""

import os
import sys
import ssl
import json
import time
import uuid
import hmac
import socket
import asyncio
import hashlib
import threading
from pathlib import Path
from datetime import datetime
from typing import Optional, Dict, Any, Callable

try:
    import psutil
except ImportError:
    psutil = None
from loguru import logger
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import paho.mqtt.client as mqtt


# ═══════════════════════════════════════════════════════════════════════
#   CRYPTOGRAPHY & TOPIC HELPERS
# ═══════════════════════════════════════════════════════════════════════

# Secrets that are public (shipped in this repository or its examples) or too short.
# Anyone who knows them can derive the fleet topic AND the AES key on the public broker.
LEGACY_DEFAULT_SECRET = "sentinel-fleet-secret-2026"
KNOWN_WEAK_SECRETS = {
    "",
    LEGACY_DEFAULT_SECRET,
    "your-random-shared-secret-key-here",
    "your_fleet_secret_here",
    "changeme",
    "secret",
}
MIN_SECRET_LENGTH = 16

# Commands an agent still accepts while running on a weak secret ("quarantine"),
# so the owner can rotate the secret remotely instead of losing the machine.
QUARANTINE_ALLOWED_COMMANDS = {"health", "status", "ping", "rotate_fleet_secret", "pc_key_exchange", "pc_key_commit"}

# Bumped whenever agents gain commands the bot relies on. Agents report it in their
# heartbeat; the bot flags PCs reporting less (or nothing) as needing /update.
AGENT_PROTOCOL_VERSION = 4

MAX_COMMAND_AGE_SECONDS = 300      # reject commands older/newer than this (clock skew tolerance)
REPLAY_CACHE_SECONDS = 900


def is_weak_secret(secret: Optional[str]) -> bool:
    value = (secret or "").strip()
    return value.lower() in KNOWN_WEAK_SECRETS or len(value) < MIN_SECRET_LENGTH


def generate_fleet_secret() -> str:
    import secrets as _secrets
    return _secrets.token_urlsafe(32)


def allow_insecure_secret() -> bool:
    return os.getenv("ALLOW_INSECURE_DEFAULT_SECRET", "").strip().lower() in ("1", "true", "yes")


# ═══════════════════════════════════════════════════════════════════════
#   LAN REQUEST SIGNING (bot -> agent direct HTTP)
# ═══════════════════════════════════════════════════════════════════════
#
# The LAN API is plain HTTP. Sending the fleet secret itself in a header
# (the old X-Agent-Secret scheme) hands it to anyone sniffing the Wi-Fi, and
# to whatever host owns a PC's last-known IP on a foreign network. Instead the
# bot signs each request with an HMAC key derived from the secret. The secret
# never leaves the machine, the body cannot be altered in transit, and a
# timestamp + one-time nonce stop replays.

LAN_AUTH_MAX_SKEW_SECONDS = 120
LAN_HEADER_TS = "X-Sentinel-Ts"
LAN_HEADER_NONCE = "X-Sentinel-Nonce"
LAN_HEADER_SIG = "X-Sentinel-Sig"


def _lan_auth_key(secret: str) -> bytes:
    return hmac.new(
        hashlib.sha256((secret or "").encode("utf-8")).digest(),
        b"sentinel-lan-auth-v1",
        hashlib.sha256,
    ).digest()


def _lan_message(method: str, raw_target: bytes, ts: str, nonce: str, body: bytes) -> bytes:
    return b"\n".join([
        method.upper().encode("ascii"),
        raw_target,
        ts.encode("ascii"),
        nonce.encode("ascii"),
        hashlib.sha256(body or b"").hexdigest().encode("ascii"),
    ])


def sign_lan_request(secret: str, method: str, raw_target: bytes, body: bytes = b"",
                     ts: Optional[float] = None, nonce: Optional[str] = None) -> Dict[str, str]:
    """Return auth headers for one LAN request. ``raw_target`` is the encoded path + '?query'."""
    import secrets as _secrets
    ts_s = str(int(ts if ts is not None else time.time()))
    nonce = nonce or _secrets.token_hex(12)
    sig = hmac.new(_lan_auth_key(secret), _lan_message(method, raw_target, ts_s, nonce, body), hashlib.sha256).hexdigest()
    return {LAN_HEADER_TS: ts_s, LAN_HEADER_NONCE: nonce, LAN_HEADER_SIG: sig}


class LanAuthVerifier:
    """Agent-side verifier for signed LAN requests (with nonce replay cache)."""

    def __init__(self, max_skew: float = LAN_AUTH_MAX_SKEW_SECONDS):
        self.max_skew = max_skew
        self._nonces: Dict[str, float] = {}
        self._lock = threading.Lock()

    def verify(self, secret: str, method: str, raw_target: bytes, body: bytes,
               headers: Dict[str, str], now: Optional[float] = None) -> tuple:
        now = now if now is not None else time.time()
        ts_s = headers.get(LAN_HEADER_TS.lower(), "")
        nonce = headers.get(LAN_HEADER_NONCE.lower(), "")
        sig = headers.get(LAN_HEADER_SIG.lower(), "")
        if not (secret and ts_s and nonce and sig):
            return False, "missing signature"
        if not ts_s.isdigit() or len(nonce) > 64:
            return False, "malformed signature"
        if abs(now - int(ts_s)) > self.max_skew:
            return False, "stale request (check PC clocks)"
        expected = hmac.new(_lan_auth_key(secret), _lan_message(method, raw_target, ts_s, nonce, body), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return False, "bad signature"
        with self._lock:
            for k in [k for k, t in self._nonces.items() if now - t > self.max_skew * 2]:
                self._nonces.pop(k, None)
            if nonce in self._nonces:
                return False, "replayed request"
            self._nonces[nonce] = now
        return True, "ok"


# ═══════════════════════════════════════════════════════════════════════
#   MQTT TLS
# ═══════════════════════════════════════════════════════════════════════

def tls_insecure_requested() -> bool:
    return os.getenv("MQTT_TLS_INSECURE", "").strip().lower() in ("1", "true", "yes")


def tls_strict_requested() -> bool:
    return os.getenv("MQTT_TLS_STRICT", "").strip().lower() in ("1", "true", "yes")


def broker_cert_is_untrusted(host: str, port: int, timeout: float = 6.0) -> bool:
    """
    True only when the broker is reachable but its certificate fails verification
    (self-signed private broker). Network errors return False: we cannot tell, so
    we keep verifying.
    """
    try:
        ctx = ssl.create_default_context(cafile=_ca_bundle())
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return False
    except ssl.SSLCertVerificationError:
        return True
    except Exception:
        return False


def _ca_bundle() -> Optional[str]:
    try:
        import certifi
        return certifi.where()
    except Exception:
        return None


def configure_mqtt_tls(client, verify: bool) -> None:
    if verify:
        client.tls_set(ca_certs=_ca_bundle(), cert_reqs=ssl.CERT_REQUIRED)
        client.tls_insecure_set(False)
    else:
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)


def decide_tls_verify(broker: str, port: int) -> bool:
    """
    Verify the broker certificate by default. Fall back to unverified TLS only for
    a broker whose certificate is untrusted (e.g. a self-signed private broker),
    so a fleet-wide OTA update can never strand agents. Payloads stay AES-GCM
    encrypted and replay-protected either way; TLS verification adds metadata
    privacy and MITM resistance on top.
    """
    if tls_insecure_requested():
        return False
    if tls_strict_requested():
        return True
    if broker_cert_is_untrusted(broker, port):
        logger.warning(
            f"MQTT broker {broker}:{port} presented an untrusted TLS certificate. Falling back to "
            "unverified TLS (payloads remain end-to-end encrypted). Set MQTT_TLS_STRICT=true to refuse instead."
        )
        return False
    return True


def is_valid_pc_name(name: Any) -> bool:
    """PC names become MQTT topic levels and fleet.json keys: no wildcards, slashes or control chars."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= 64
        and not any(c in "/+#\\" or ord(c) < 32 for c in name)
    )


def mark_outdated(res: dict, pc_name: str, cmd: str) -> dict:
    """
    Agents older than the bot answer new commands with "Unknown command: 'x'".
    Flag those replies and turn the raw error into an actionable message.
    """
    if isinstance(res, dict) and not res.get("ok") and str(res.get("error", "")).lower().startswith("unknown command"):
        res = dict(res)
        res["outdated_agent"] = True
        res["raw_error"] = res.get("error")
        res["error"] = (f"{pc_name} is running an older Sentinel agent that doesn't support this feature yet "
                        f"('{cmd}'). Send /update to upgrade it — old agents are supported.")
    return res


class ReplayGuard:
    """
    Rejects stale, duplicated or mis-addressed commands.

    The broker is public: anyone can record encrypted payloads and publish them
    again later. Each command therefore carries an epoch ``ts``, a unique ``id``
    and the ``target`` PC name.
    """

    def __init__(self, max_age: float = MAX_COMMAND_AGE_SECONDS, cache_seconds: float = REPLAY_CACHE_SECONDS):
        self.max_age = max_age
        self.cache_seconds = cache_seconds
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def check(self, data: dict, pc_name: str, now: Optional[float] = None) -> tuple:
        now = now if now is not None else time.time()
        try:
            ts = float(data.get("ts"))
        except (TypeError, ValueError):
            return False, "missing timestamp (sender must be updated)"
        if abs(now - ts) > self.max_age:
            return False, f"stale command ({int(now - ts)}s old)"
        target = data.get("target")
        if target is not None and str(target) != str(pc_name):
            return False, f"command addressed to '{target}'"
        req_id = str(data.get("id") or "")
        if not req_id:
            return False, "missing command id"
        with self._lock:
            for k in [k for k, t in self._seen.items() if now - t > self.cache_seconds]:
                self._seen.pop(k, None)
            if req_id in self._seen:
                return False, "replayed command id"
            self._seen[req_id] = now
        return True, "ok"


def derive_fleet_id(secret: str) -> str:
    """Topic namespace derived from a secret (legacy fleets) — 12 hex chars."""
    return hashlib.sha256(((secret or "").strip() + "_fleet_salt").encode("utf-8")).hexdigest()[:12]


def is_valid_fleet_id(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 12 and all(c in "0123456789abcdef" for c in value)


def generate_pc_key() -> str:
    """A fresh random per-PC key. Each agent only ever holds its own."""
    import secrets as _secrets
    return _secrets.token_urlsafe(32)


# Per-PC keys are agreed with a key exchange so the key itself never crosses the
# broker. Issuing it encrypted under the shared secret would let anyone holding
# that secret read the new key off the public broker.
#
# The exchange is hybrid: X25519 plus ML-KEM-768 (FIPS 203). The broker is public,
# so traffic can be recorded today and attacked later; a quantum computer would
# break X25519 alone. The derived key stays safe while either algorithm holds.
# ML-KEM needs cryptography >= 48. A peer without it falls back to X25519 only,
# and the bot records and reports that.

KEX_HYBRID = "x25519+mlkem768"
KEX_CLASSICAL = "x25519"


def mlkem_keypair() -> tuple:
    """Return (private_key, public_key_b64), or (None, None) if ML-KEM is unavailable here."""
    import base64
    try:
        from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
        priv = MLKEM768PrivateKey.generate()
    except Exception:  # library too old, or its backend lacks ML-KEM
        return None, None
    return priv, base64.b64encode(priv.public_key().public_bytes_raw()).decode("ascii")


def mlkem_encapsulate(peer_pub_b64: str) -> tuple:
    """Return (shared_secret, ciphertext_b64) for the peer's ML-KEM-768 public key."""
    import base64
    from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PublicKey
    peer = MLKEM768PublicKey.from_public_bytes(base64.b64decode(peer_pub_b64, validate=True))
    shared, ciphertext = peer.encapsulate()
    return shared, base64.b64encode(ciphertext).decode("ascii")


def mlkem_decapsulate(priv, ciphertext_b64: str) -> bytes:
    import base64
    return priv.decapsulate(base64.b64decode(ciphertext_b64, validate=True))


def x25519_keypair() -> tuple:
    """Return (private_key, public_key_b64)."""
    import base64
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return priv, base64.b64encode(pub).decode("ascii")


def derive_exchanged_pc_key(priv, peer_pub_b64: str, pc_name: str, fleet_id: str,
                            kem_shared: bytes = b"", transcript: tuple = ()) -> str:
    """
    Derive the per-PC key. With ``kem_shared`` the result is the hybrid key, bound to
    ``transcript`` = (bot_pub, agent_pub, bot_kem_pub, kem_ct) as sent on the wire, so
    any altered message makes the two sides derive different keys and the commit fails.
    """
    import base64
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes
    peer = X25519PublicKey.from_public_bytes(base64.b64decode(peer_pub_b64))
    shared = priv.exchange(peer)
    info = f"sentinel-pc-key-v1|{fleet_id}|{pc_name}".encode("utf-8")
    if kem_shared:
        digest = hashlib.sha256("|".join(transcript).encode("utf-8")).hexdigest()
        info = f"sentinel-pc-key-v2|{KEX_HYBRID}|{fleet_id}|{pc_name}|{digest}".encode("utf-8")
        shared = kem_shared + shared
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(shared)
    return base64.urlsafe_b64encode(key).rstrip(b"=").decode("ascii")


def pc_key_commit_proof(pc_key: str) -> str:
    """Proof that the committer knows the exchanged key (only the bot and the agent do)."""
    return hmac.new(pc_key.encode("utf-8"), b"sentinel-pc-key-commit", hashlib.sha256).hexdigest()


class FleetCrypto:
    """
    AES-256-GCM encryption/decryption with a fleet secret or a per-PC key.

    ``fleet_id`` pins the MQTT topic namespace. Per-PC keys can't derive it
    (every PC has a different key), so it is passed explicitly once a fleet
    uses per-PC keys.
    """

    def __init__(self, secret: str, fleet_id: Optional[str] = None):
        secret = (secret or "").strip()
        if not secret:
            # Kept only so legacy fleets keep talking; such agents run in quarantine.
            secret = LEGACY_DEFAULT_SECRET
        self.secret = secret
        self.is_weak = is_weak_secret(secret)
        self.key = hashlib.sha256(secret.encode("utf-8")).digest()
        self.aesgcm = AESGCM(self.key)
        self.fleet_id = fleet_id if is_valid_fleet_id(fleet_id) else derive_fleet_id(secret)

    def encrypt(self, payload: dict) -> bytes:
        """Encrypt JSON dict with a random 12-byte nonce."""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(12)
        ciphertext = self.aesgcm.encrypt(nonce, data, None)
        return nonce + ciphertext

    def decrypt(self, raw_bytes: bytes) -> Optional[dict]:
        """Decrypt raw bytes (nonce + ciphertext + tag) back into JSON dict."""
        try:
            if len(raw_bytes) < 28:
                return None
            nonce = raw_bytes[:12]
            ciphertext = raw_bytes[12:]
            data = self.aesgcm.decrypt(nonce, ciphertext, None)
            return json.loads(data.decode("utf-8"))
        except Exception as e:
            logger.debug(f"Decryption failed: {e}")
            return None


def get_network_info() -> Dict[str, str]:
    """Detect local IP and determine if PC is on LAN, Cellular, or Hotspot."""
    lan_ip = "127.0.0.1"
    net_type = "Unknown"

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass

    # Inspect network interfaces
    try:
        if psutil:
            for iface_name, addrs in psutil.net_if_addrs().items():
                name_lower = iface_name.lower()
                for addr in addrs:
                    if addr.family == socket.AF_INET and addr.address == lan_ip:
                        if any(k in name_lower for k in ["cell", "mobile", "wwan", "lte", "modem", "tether"]):
                            net_type = f"Mobile Data / Dongle ({lan_ip})"
                        elif "wi-fi" in name_lower or "wireless" in name_lower or "wlan" in name_lower:
                            if lan_ip.startswith("192.168.43.") or lan_ip.startswith("172.20.10."):
                                net_type = f"Phone Hotspot ({lan_ip})"
                            else:
                                net_type = f"Wi-Fi ({lan_ip})"
                        elif "ethernet" in name_lower or "eth" in name_lower or "local area" in name_lower:
                            net_type = f"Ethernet ({lan_ip})"
                        elif lan_ip.startswith("100."):
                            net_type = f"Cellular CGNAT ({lan_ip})"
                        else:
                            net_type = f"Network ({lan_ip})"
                        break
    except Exception:
        pass

    if net_type == "Unknown":
        net_type = f"LAN ({lan_ip})"

    mac, broadcast = get_interface_mac_and_broadcast(lan_ip)
    return {"ip": lan_ip, "type": net_type, "mac": mac, "broadcast": broadcast}


def get_interface_mac_and_broadcast(lan_ip: str) -> tuple:
    """MAC address and IPv4 broadcast address of the interface that owns ``lan_ip``."""
    mac, broadcast = "", ""
    try:
        if not psutil:
            return mac, broadcast
        af_link = getattr(psutil, "AF_LINK", -1)
        for _name, addrs in psutil.net_if_addrs().items():
            if not any(a.family == socket.AF_INET and a.address == lan_ip for a in addrs):
                continue
            for a in addrs:
                if a.family == af_link and a.address:
                    mac = a.address.replace("-", ":").upper()
                elif a.family == socket.AF_INET and a.address == lan_ip:
                    broadcast = a.broadcast or ""
                    if not broadcast and a.netmask:
                        import ipaddress
                        broadcast = str(ipaddress.IPv4Network(f"{lan_ip}/{a.netmask}", strict=False).broadcast_address)
            break
    except Exception:
        pass
    return mac, broadcast


# ═══════════════════════════════════════════════════════════════════════
#   AGENT RELAY (Runs on each Monitored PC)
# ═══════════════════════════════════════════════════════════════════════

class FleetAgentRelay:
    """
    Outbound MQTT bridge running on each PC.
    Works behind CGNAT, mobile hotspots, cellular modems, or local LAN.
    """

    def __init__(
        self,
        pc_name: str,
        secret: str,
        broker: str = "broker.emqx.io",
        port: int = 8883,
        use_tls: bool = True,
        command_handler: Optional[Callable[[dict], Any]] = None,
        fleet_id: Optional[str] = None,
        extra_status: Optional[Callable[[], dict]] = None,
    ):
        self.pc_name = pc_name
        self.crypto = FleetCrypto(secret, fleet_id)
        self.extra_status = extra_status
        self.broker = broker
        self.port = port
        self.use_tls = use_tls
        self.command_handler = command_handler
        self.replay_guard = ReplayGuard()
        self.quarantined = self.crypto.is_weak and not allow_insecure_secret()
        if self.quarantined:
            logger.critical(
                "FLEET_SECRET is missing, default or too short — anyone could command this PC via the public "
                "broker. Agent is in QUARANTINE (only status/health/rotate_fleet_secret accepted). "
                "Send /rotatesecret from the bot, or set a strong FLEET_SECRET in agent.env."
            )
        self.client: Optional[mqtt.Client] = None
        self.is_connected = False
        self._running = False
        self._heartbeat_thread: Optional[threading.Thread] = None
        self.tls_verify = True

        # Topics
        prefix = f"sentinel/{self.crypto.fleet_id}"
        self.topic_status = f"{prefix}/status/{self.pc_name}"
        self.topic_cmd = f"{prefix}/cmd/{self.pc_name}"
        self.topic_resp = f"{prefix}/resp/{self.pc_name}"
        self.topic_alert = f"{prefix}/alert/{self.pc_name}"

    def start(self):
        """Start the agent relay client in a background thread."""
        self._running = True
        if self.use_tls:
            self.tls_verify = decide_tls_verify(self.broker, self.port)
        self._connect_client()

        # Start background heartbeat
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_worker, daemon=True)
        self._heartbeat_thread.start()

    def _connect_client(self):
        # Random client id: the broker is public, so don't publish the PC name in it.
        client_id = f"sentinel_{uuid.uuid4().hex[:12]}"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id)

        if self.use_tls:
            configure_mqtt_tls(self.client, self.tls_verify)

        # LWT: If agent disconnects abruptly, broker sets status to offline
        offline_payload = self.crypto.encrypt({
            "status": "offline",
            "pc_name": self.pc_name,
            "timestamp": datetime.now().isoformat(),
        })
        self.client.will_set(self.topic_status, offline_payload, qos=1, retain=True)

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=2, max_delay=30)

        try:
            logger.info(f"Connecting Fleet Relay to {self.broker}:{self.port} (TLS={self.use_tls}, verify={self.tls_verify})...")
            self.client.connect_async(self.broker, self.port, keepalive=60)
            self.client.loop_start()
        except Exception as e:
            logger.error(f"Relay connect error: {e}")

    def stop(self):
        """Clean shutdown of relay."""
        self._running = False
        if self.client:
            try:
                offline_payload = self.crypto.encrypt({
                    "status": "offline",
                    "pc_name": self.pc_name,
                    "timestamp": datetime.now().isoformat(),
                })
                self.client.publish(self.topic_status, offline_payload, qos=1, retain=True)
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass

    def _on_connect(self, client, userdata, flags, rc, props=None):
        if rc == 0:
            self.is_connected = True
            logger.info(f"Fleet Relay connected! Subscribing to command topic for {self.pc_name}")
            client.subscribe(self.topic_cmd, qos=1)
            self.publish_status("online")
        else:
            logger.warning(f"Fleet Relay connect failed with code {rc}")

    def _on_disconnect(self, client, userdata, disconnect_flags, rc, props=None):
        self.is_connected = False
        logger.warning(f"Fleet Relay disconnected (rc={rc}). Will auto-reconnect...")

    def _on_message(self, client, userdata, msg):
        try:
            data = self.crypto.decrypt(msg.payload)
            if not data:
                return

            req_id = data.get("id", "")
            cmd = data.get("cmd", "")

            ok, reason = self.replay_guard.check(data, self.pc_name)
            if not ok:
                logger.warning(f"Dropped fleet command [{cmd}] (req_id={req_id}): {reason}")
                return

            if self.quarantined and cmd not in QUARANTINE_ALLOWED_COMMANDS:
                logger.warning(f"Quarantine: refused fleet command [{cmd}] — weak fleet secret")
                self.send_response({
                    "id": req_id, "ok": False,
                    "error": "Agent is in security quarantine (weak/default FLEET_SECRET). "
                             "Run /rotatesecret in the bot to secure this PC.",
                })
                return

            logger.info(f"Received fleet command [{cmd}] (req_id={req_id})")

            if self.command_handler:
                threading.Thread(
                    target=self._dispatch_command,
                    args=(req_id, data),
                    daemon=True,
                ).start()
        except Exception as e:
            logger.error(f"Error handling relay message: {e}")

    def _dispatch_command(self, req_id: str, data: dict):
        try:
            res = self.command_handler(data)
            if not isinstance(res, dict):
                res = {"ok": True, "result": res}
            res["id"] = req_id
            self.send_response(res)
        except Exception as e:
            logger.error(f"Command execution error: {e}")
            self.send_response({"id": req_id, "ok": False, "error": str(e)})

    def send_response(self, response_data: dict):
        """Send encrypted response back to the Central Bot with packet size protection."""
        if not self.client or not self.is_connected:
            return
        try:
            payload = self.crypto.encrypt(response_data)
            # Guard against public MQTT broker packet limits (256KB-1MB)
            if len(payload) > 220 * 1024:
                logger.warning(f"Relay response payload ({len(payload)} bytes) is near broker limit. Pruning list items...")
                if "items" in response_data and isinstance(response_data["items"], list):
                    response_data["items"] = response_data["items"][:50]
                    response_data["truncated"] = True
                    payload = self.crypto.encrypt(response_data)
            self.client.publish(self.topic_resp, payload, qos=1)
        except Exception as e:
            logger.error(f"Failed to send response: {e}")

    def send_alert(self, alert_data: dict):
        """Send asynchronous alert (e.g. alarm triggered) to the Central Bot."""
        if not self.client or not self.is_connected:
            return
        try:
            alert_data["pc_name"] = self.pc_name
            alert_data["timestamp"] = datetime.now().isoformat()
            payload = self.crypto.encrypt(alert_data)
            self.client.publish(self.topic_alert, payload, qos=1)
        except Exception as e:
            logger.error(f"Failed to send alert: {e}")

    def publish_status(self, status: str = "online"):
        """Publish updated online telemetry."""
        if not self.client or not self.is_connected:
            return
        net = get_network_info()
        data = {
            "status": status,
            "pc_name": self.pc_name,
            "hostname": socket.gethostname(),
            "ip": net["ip"],
            "network": net["type"],
            "mac": net.get("mac", ""),
            "broadcast": net.get("broadcast", ""),
            "cpu": psutil.cpu_percent(interval=None) if psutil else 0.0,
            "ram": psutil.virtual_memory().percent if psutil else 0.0,
            "timestamp": datetime.now().isoformat(),
        }
        if self.extra_status:
            try:
                data.update(self.extra_status() or {})
            except Exception as e:
                logger.debug(f"extra status provider failed: {e}")
        self.client.publish(self.topic_status, self.crypto.encrypt(data), qos=1, retain=True)

    def _heartbeat_worker(self):
        """Periodic telemetry heartbeat every 20 seconds with proactive auto-reconnect."""
        discon_cycles = 0
        while self._running:
            time.sleep(20)
            if self.is_connected:
                discon_cycles = 0
                try:
                    self.publish_status("online")
                except Exception:
                    pass
            else:
                discon_cycles += 1
                # A private broker may have switched to a self-signed cert: re-check before we strand the PC.
                if (discon_cycles % 6 == 0 and self.use_tls and self.tls_verify
                        and not tls_strict_requested() and broker_cert_is_untrusted(self.broker, self.port)):
                    logger.warning("Broker certificate is untrusted; reconnecting with unverified TLS.")
                    self.tls_verify = False
                    try:
                        self.client.loop_stop()
                        self.client.disconnect()
                    except Exception:
                        pass
                    self._connect_client()
                    continue
                if discon_cycles >= 2:
                    try:
                        logger.info("Fleet Relay connection inactive. Proactively triggering reconnect...")
                        self.client.reconnect()
                    except Exception as rec_err:
                        logger.debug(f"Proactive reconnect notice: {rec_err}")


# ═══════════════════════════════════════════════════════════════════════
#   COMMANDER RELAY (Runs inside Central Telegram Bot)
# ═══════════════════════════════════════════════════════════════════════

class FleetCommanderRelay:
    """
    Central Controller relay inside bot.py.
    Listens for all PC heartbeats and dispatches encrypted commands.
    """

    def __init__(
        self,
        secret: str,
        broker: str = "broker.emqx.io",
        port: int = 8883,
        use_tls: bool = True,
        on_alert_callback: Optional[Callable[[dict], None]] = None,
        on_status_callback: Optional[Callable[[str, dict, bool], None]] = None,
        fleet_id: Optional[str] = None,
        pc_keys: Optional[Dict[str, str]] = None,
        pending_pc_keys: Optional[Dict[str, str]] = None,
        on_key_confirmed: Optional[Callable[[str], None]] = None,
        on_legacy_status: Optional[Callable[[str, dict], None]] = None,
    ):
        # self.crypto = shared/enrollment secret, used for PCs without their own key.
        self.crypto = FleetCrypto(secret, fleet_id)
        self.fleet_id = self.crypto.fleet_id
        self._pc_crypto: Dict[str, FleetCrypto] = {}
        self._pending_crypto: Dict[str, FleetCrypto] = {}
        for name, key in (pc_keys or {}).items():
            if key:
                self._pc_crypto[name] = FleetCrypto(key, self.fleet_id)
        for name, key in (pending_pc_keys or {}).items():
            if key:
                self._pending_crypto[name] = FleetCrypto(key, self.fleet_id)
        self.on_key_confirmed = on_key_confirmed
        self.on_legacy_status = on_legacy_status
        self.broker = broker
        self.port = port
        self.use_tls = use_tls
        self.on_alert_callback = on_alert_callback
        self.on_status_callback = on_status_callback
        self.client: Optional[mqtt.Client] = None
        self.is_connected = False
        self.pcs: Dict[str, dict] = {}  # pc_name -> {status, ip, network, last_seen, ...}
        self._pending_requests: Dict[str, asyncio.Future] = {}
        self._pending_targets: Dict[str, str] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        prefix = f"sentinel/{self.crypto.fleet_id}"
        self.prefix = prefix
        self.topic_status_wildcard = f"{prefix}/status/+"
        self.topic_resp_wildcard = f"{prefix}/resp/+"
        self.topic_alert_wildcard = f"{prefix}/alert/+"

    def start(self, loop: asyncio.AbstractEventLoop):
        """Start commander MQTT listener."""
        self._loop = loop
        client_id = f"sentinel_{uuid.uuid4().hex[:12]}"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id)

        if self.use_tls:
            configure_mqtt_tls(self.client, decide_tls_verify(self.broker, self.port))

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=2, max_delay=30)

        try:
            logger.info(f"Connecting Fleet Commander Relay to {self.broker}:{self.port}...")
            self.client.connect_async(self.broker, self.port, keepalive=60)
            self.client.loop_start()
        except Exception as e:
            logger.error(f"Commander relay connect error: {e}")

    def stop(self):
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass

    def _on_connect(self, client, userdata, flags, rc, props=None):
        if rc == 0:
            self.is_connected = True
            logger.info("Fleet Commander Relay connected! Subscribing to fleet topics...")
            client.subscribe([
                (self.topic_status_wildcard, 1),
                (self.topic_resp_wildcard, 1),
                (self.topic_alert_wildcard, 1),
            ])
        else:
            logger.warning(f"Commander Relay connect failed with rc={rc}")

    def _on_disconnect(self, client, userdata, disconnect_flags, rc, props=None):
        self.is_connected = False
        logger.warning(f"Commander Relay disconnected (rc={rc}). Will auto-reconnect...")

    # ── per-PC key management ──
    def has_pc_key(self, pc_name: str) -> bool:
        return pc_name in self._pc_crypto

    def set_pending_pc_key(self, pc_name: str, key: str) -> None:
        """Key sent to an agent but not yet confirmed (the agent may switch before we hear back)."""
        self._pending_crypto[pc_name] = FleetCrypto(key, self.fleet_id)

    def confirm_pc_key(self, pc_name: str) -> None:
        pending = self._pending_crypto.pop(pc_name, None)
        if pending:
            self._pc_crypto[pc_name] = pending
            if self.on_key_confirmed:
                try:
                    self.on_key_confirmed(pc_name)
                except Exception as e:
                    logger.error(f"on_key_confirmed error: {e}")

    def drop_pending_pc_key(self, pc_name: str) -> None:
        self._pending_crypto.pop(pc_name, None)

    def crypto_for(self, pc_name: str, use_legacy: bool = False) -> FleetCrypto:
        if not use_legacy and pc_name in self._pc_crypto:
            return self._pc_crypto[pc_name]
        return self.crypto

    def _decrypt_from(self, pc_name: str, payload: bytes, topic: str) -> Optional[dict]:
        """
        Decrypt a message published on a PC's topic. A PC that has its own key is
        ONLY trusted under that key: another agent (or anyone holding the shared
        enrollment secret) cannot impersonate it.
        """
        pending = self._pending_crypto.get(pc_name)
        if pending:
            data = pending.decrypt(payload)
            if data is not None:
                logger.info(f"Per-PC key confirmed for {pc_name}")
                self.confirm_pc_key(pc_name)
                return data
        own = self._pc_crypto.get(pc_name)
        if own:
            data = own.decrypt(payload)
            if data is not None:
                return data
            legacy = self.crypto.decrypt(payload)
            if legacy is not None and "/status/" in topic and legacy.get("status") == "online" and self.on_legacy_status:
                self._run_callback(self.on_legacy_status, pc_name, legacy)
            return None
        return self.crypto.decrypt(payload)

    def _run_callback(self, cb, *args):
        try:
            if self._loop:
                self._loop.call_soon_threadsafe(cb, *args)
            else:
                cb(*args)
        except Exception as e:
            logger.error(f"Relay callback error: {e}")

    def _on_message(self, client, userdata, msg):
        try:
            topic = msg.topic
            topic_pc = topic.split("/")[-1]
            if not is_valid_pc_name(topic_pc):
                return
            data = self._decrypt_from(topic_pc, msg.payload, topic)
            if not data:
                return

            if "/status/" in topic:
                pc_name = data.get("pc_name") or topic.split("/")[-1]
                if not is_valid_pc_name(pc_name) or pc_name != topic.split("/")[-1]:
                    logger.warning(f"Ignoring status with invalid/mismatched PC name: {str(pc_name)[:80]!r}")
                    return
                data["last_seen"] = time.time()
                is_new = pc_name not in self.pcs
                was_offline = (self.pcs.get(pc_name, {}).get("status") == "offline") if not is_new else False
                data["key_mode"] = "pc" if pc_name in self._pc_crypto else "shared"
                self.pcs[pc_name] = data
                logger.debug(f"Fleet PC status update: {pc_name} -> {data.get('status')} ({data.get('network')})")
                if self.on_status_callback and (is_new or was_offline) and data.get("status") == "online":
                    try:
                        if self._loop:
                            self._loop.call_soon_threadsafe(self.on_status_callback, pc_name, data, is_new)
                        else:
                            self.on_status_callback(pc_name, data, is_new)
                    except Exception as cb_err:
                        logger.error(f"Error in on_status_callback: {cb_err}")

            elif "/resp/" in topic:
                req_id = data.get("id")
                if req_id and req_id in self._pending_requests and self._pending_targets.get(req_id) == topic_pc:
                    self._pending_targets.pop(req_id, None)
                    future = self._pending_requests.pop(req_id)
                    if self._loop and not future.done():
                        self._loop.call_soon_threadsafe(future.set_result, data)

            elif "/alert/" in topic:
                logger.warning(f"Fleet alert received: {data}")
                if self.on_alert_callback:
                    if self._loop:
                        self._loop.call_soon_threadsafe(self.on_alert_callback, data)
                    else:
                        self.on_alert_callback(data)

        except Exception as e:
            logger.error(f"Commander on_message error: {e}")

    async def send_command(
        self, pc_name: str, cmd: str, params: Optional[dict] = None, timeout: float = 30.0, retries: int = 1,
        use_legacy: bool = False,
    ) -> dict:
        """
        Send encrypted command to a PC and await response.
        Works across mobile data, LAN, or any network.
        Gracefully handles network jitter, brief disconnects, and packet loss.
        """
        # If briefly disconnected, wait up to 6s for auto-reconnect before giving up
        if not self.is_connected:
            logger.info(f"Relay temporarily disconnected. Waiting up to 6s for reconnect before sending '{cmd}'...")
            wait_start = time.time()
            while not self.is_connected and (time.time() - wait_start < 6.0):
                await asyncio.sleep(0.3)

        if not self.is_connected:
            return {
                "ok": False,
                "error": "Relay broker not connected. Network connection may be down or severely unstable.",
            }

        last_error = ""
        topic = f"{self.prefix}/cmd/{pc_name}"

        for attempt in range(retries + 1):
            req_id = uuid.uuid4().hex
            payload_dict = {
                "id": req_id,
                "cmd": cmd,
                "params": params or {},
                "timestamp": datetime.now().isoformat(),
                "ts": time.time(),          # replay protection (epoch, timezone independent)
                "target": pc_name,          # binds the command to one PC
            }

            future = self._loop.create_future()
            self._pending_requests[req_id] = future
            self._pending_targets[req_id] = pc_name
            raw_payload = self.crypto_for(pc_name, use_legacy=use_legacy).encrypt(payload_dict)

            try:
                self.client.publish(topic, raw_payload, qos=1)
                return mark_outdated(await asyncio.wait_for(future, timeout=timeout), pc_name, cmd)
            except asyncio.TimeoutError:
                self._pending_requests.pop(req_id, None)
                last_error = f"PC '{pc_name}' did not respond within {int(timeout)}s (unstable connection or PC is busy/sleeping)."
                if attempt < retries:
                    logger.warning(f"Command '{cmd}' to '{pc_name}' timed out after {timeout}s. Retrying once...")
                    await asyncio.sleep(1.0)
                    continue
                return {"ok": False, "error": last_error}
            except Exception as e:
                self._pending_requests.pop(req_id, None)
                last_error = f"Failed to send command: {e}"
                if attempt < retries:
                    logger.warning(f"Command '{cmd}' to '{pc_name}' failed with {e}. Retrying...")
                    await asyncio.sleep(1.0)
                    continue
                return {"ok": False, "error": last_error}

        return {"ok": False, "error": last_error or "Command failed"}

    def get_pc_list(self) -> Dict[str, dict]:
        """Return dict of all registered PCs and their live status."""
        # Check staleness: if last_seen > 90 seconds ago and status is online, mark as possibly idle/offline
        now = time.time()
        for name, info in self.pcs.items():
            if info.get("status") == "online" and (now - info.get("last_seen", 0) > 90):
                info["status"] = "offline"
        return dict(self.pcs)
